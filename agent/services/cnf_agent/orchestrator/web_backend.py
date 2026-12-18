"""R3 编排智能体本地 Web 后端适配层（替换旧 kubectl-ai）。

提供受控的异步编排执行、五阶段人话进度、视频样本上传、手动保存历史、
JSON 证据导出，以及基于 kubeconfig 的边缘视频处理容器启停/迁移能力。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any
from uuid import uuid4

from ..runtime.model_config import DeepSeekSettings
from ..runtime.configuration import APP_ROOT, runtime_configuration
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
from .k8s_runtime import DEFAULT_KUBECONFIG, K8sRuntimeDriver
from .live_runner import reset_live_environment, run_live_agent_chain
from .perception import ClusterPerceptor
from .planner import DeepSeekPlanner, PlanningOutcome, RuleBaselinePlanner, plan_with_repair
from .scheduler import DryRunFunctionAdapter, execute_proposal, recover_operation

REPO_ROOT = APP_ROOT
_RUNTIME = runtime_configuration()
DEFAULT_DEEPSEEK_CONFIG = _RUNTIME.local_path('model_config')
DEFAULT_BUILTIN_VIDEO = _RUNTIME.local_path('builtin_video')
WORK_DIR = _RUNTIME.local_path('state_dir')
SAVED_DIR = WORK_DIR / 'agent-saved'
UPLOAD_DIR = WORK_DIR / 'agent-uploads'
JOB_ID_RE = r'[a-f0-9]{12,32}'
MAX_VIDEO_BYTES = 20 * 1024 * 1024

NF_LABELS: dict[str, str] = {
    'traffic-identification': '流量识别',
    'business-steering': '业务引导',
    'edge-video-processing': '边缘视频处理',
    'native-assurance': '原生保障',
}

NODE_LABELS: dict[str, str] = {
    'lhm-virtual-machine': 'VM1 核心节点',
    'worker-upf': 'VM2 用户面节点',
    'ran-test': 'VM3 边缘节点',
}

BUSINESS_LABELS: dict[str, str] = {
    'video': '视频业务',
    'large_transfer': '大传输业务',
    'unknown': '未识别业务',
}

MODE_LABELS: dict[str, str] = {
    'plan': '方案确定',
    'dry_run': '离线演练',
    'live': '集群落实',
}

CHECK_LABELS: dict[str, str] = {
    'ref_binding': '引用与身份绑定',
    'observation_fresh': '现场观测时效性',
    'intent_sources': '需求来源与可追溯性',
    'intent_completeness': '业务意图完整性',
    'chain_and_catalog': '功能链与能力目录匹配',
    'capability_and_budget': '共享下行容量与能力边界',
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fmt_ms(ms: float | None) -> str:
    if ms is None:
        return '—'
    return f'{ms / 1000.0:.2f} s'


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
        InstanceItem(instance_id='r3-assure-03', function_id='native-assurance', state='ready', observed_at=now),
    )
    cap = CapacityItem(
        pool_ref='r3-native-qos-dl-root',
        ref='cap-dl-root',
        owner={'type': 'native_backend', 'backend_ref': 'r3-assure-03'},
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


CALL_FLOW_LANES: list[dict[str, str]] = [
    {'id': 'agent', 'label': 'Agent 编排器'},
    {'id': 'k8s', 'label': 'K8s API'},
    {'id': 'steer', 'label': '引导网关'},
    {'id': 'pcf_smf', 'label': 'PCF / SMF'},
    {'id': 'upf', 'label': 'OAI UPF'},
]


def _blank_stages() -> list[dict[str, Any]]:
    return [
        {'id': 'decision', 'index': 1, 'title': '① 编排决策', 'status': 'idle', 'summary': '待运行', 'elapsedMs': None, 'details': []},
        {'id': 'validate', 'index': 2, 'title': '② 下发前校验', 'status': 'idle', 'summary': '待运行', 'elapsedMs': None, 'details': []},
        {'id': 'dispatch', 'index': 3, 'title': '③ 提交容器调度', 'status': 'idle', 'summary': '待运行', 'elapsedMs': None, 'details': []},
        {'id': 'container', 'index': 4, 'title': '④ 等待容器就绪（拉取或者复用镜像）', 'status': 'idle', 'summary': '待运行', 'elapsedMs': None, 'details': []},
        {'id': 'policy', 'index': 5, 'title': '⑤ 配置业务参数', 'status': 'idle', 'summary': '待运行', 'elapsedMs': None, 'details': []},
        {'id': 'effective', 'index': 6, 'title': '⑥ 配置生效', 'status': 'idle', 'summary': '待运行', 'elapsedMs': None, 'details': []},
    ]


def _blank_replan() -> dict[str, Any]:
    return {
        'triggered': False,
        'rounds': 0,
        'elapsedMs': 0.0,
        'elapsedText': '0.00 s',
        'summary': '首轮校验直接通过，未触发重规划',
        'details': [],
    }


def _startup_label(startup_mode: str | None) -> str:
    return {
        'cold_start': '冷启动（0→1 拉起）',
        'reuse': '实例复用',
        'dry_run': '离线演练',
        'plan': '方案确定',
    }.get(str(startup_mode or ''), '待判定')


def _format_perception_details(snapshot: ObservationSnapshot, source_label: str) -> tuple[str, list[dict[str, Any]]]:
    ready_nodes = sum(1 for n in snapshot.nodes.items if n.ready)
    total_nodes = len(snapshot.nodes.items)
    ready_insts = sum(1 for i in snapshot.instances.items if i.state == 'ready')
    total_insts = len(snapshot.instances.items)
    cap_item = snapshot.capacity.items[0] if snapshot.capacity.items else None
    headroom = cap_item.headroom if (cap_item and cap_item.headroom is not None) else None
    limit = cap_item.limit if (cap_item and cap_item.limit is not None) else None
    cap_text = (
        f'可用 {headroom:.1f} / {limit:.1f} Mbps'
        if (headroom is not None and limit is not None)
        else '未知（保障实例未上报）'
    )
    headroom_summary = f'可用下行 {headroom:.1f} Mbps' if headroom is not None else '下行余量待核实'

    node_lines = [
        f"{NODE_LABELS.get(n.name, n.name)}：{'就绪' if n.ready else '异常'}"
        for n in snapshot.nodes.items
    ]
    nf_lines = [
        f"{NF_LABELS.get(i.function_id, i.function_id)}：{'就绪' if i.state == 'ready' else i.state}"
        for i in snapshot.instances.items
    ]
    cap_lines = [
        f'数据来源：{source_label}',
        f'UPF 共享下行容量：{cap_text}',
    ]
    human_issues = [
        '当前占用带宽按各业务实时绑定查询' if iss == 'live_committed_bandwidth_requires_per_binding_state_query' else iss
        for iss in snapshot.issues[:3]
    ]
    if human_issues:
        cap_lines.append('说明：' + '；'.join(human_issues))

    summary = f'{ready_nodes}/{total_nodes} 节点正常，{ready_insts}/{total_insts} 类网络功能就绪，{headroom_summary}'
    details = [
        {'group': '集群节点', 'items': node_lines},
        {'group': '网络功能与带宽', 'items': nf_lines + cap_lines},
    ]
    return summary, details


def _service_chains(outcome: PlanningOutcome) -> list[dict[str, Any]]:
    """Expose validated logical order, independent of scheduling waves or UI copy."""
    if outcome.validation.status != 'passed':
        return []
    proposal = outcome.proposal
    intents = {d.key: d.intent for d in proposal.model_output.intents}
    chains = []
    for chain in proposal.model_output.chains:
        key = chain.intent_key
        if key not in outcome.validation.preparation_intent_keys:
            continue
        intent = intents[key]
        chains.append(dict(slot=intent.user_slot, service=proposal.service_id_map[key],
                           label=BUSINESS_LABELS.get(intent.business, intent.business),
                           steps=[dict(functionId=s.function_id, node=s.node)
                                  for s in chain.steps if s.activation == 'planned']))
    return chains


def _format_plan_details(outcome: PlanningOutcome) -> tuple[str, list[dict[str, Any]], float]:
    val = outcome.validation
    mo = outcome.proposal.model_output
    chains_by_key = {c.intent_key: c for c in mo.chains}

    chain_lines: list[str] = []
    est_bw = 0.0
    for draft in mo.intents:
        slot = (draft.intent.user_slot or '未指定终端').upper()
        biz = BUSINESS_LABELS.get(draft.intent.business, draft.intent.business)
        chain = chains_by_key.get(draft.key)
        step_names = [NF_LABELS.get(s.function_id, s.function_id) for s in chain.steps] if chain else []
        bw_parts: list[str] = []
        for bw in draft.intent.bandwidth_targets:
            if bw.min_mbps is not None:
                bw_parts.append(f'下行 ≥ {bw.min_mbps:g} Mbps')
                est_bw += float(bw.min_mbps)
            if bw.max_mbps is not None:
                bw_parts.append(f'下行 ≤ {bw.max_mbps:g} Mbps')
                if bw.min_mbps is None:
                    est_bw += float(bw.max_mbps)
        bw_text = f"（{'，'.join(bw_parts)}）" if bw_parts else ''
        chain_lines.append(f"{slot} {biz}：{' → '.join(step_names) if step_names else '无执行步骤'}{bw_text}")

    if not chain_lines:
        chain_lines.append('未解析到有效的 5G 业务编排意图。')

    check_lines: list[str] = []
    for chk in val.checks:
        label = CHECK_LABELS.get(chk.rule_id, chk.rule_id)
        mark = '✓ 通过' if chk.status == 'passed' else ('✗ 未通过' if chk.status == 'failed' else '— 未运行')
        check_lines.append(f'{mark} · {label}')

    issue_lines: list[str] = []
    for item in mo.unresolved:
        q = f'（{item.question}）' if item.question else ''
        issue_lines.append(f'信息待补充：{item.message}{q}')
    for iss in val.issues:
        q = f'（{iss.question}）' if iss.question else ''
        issue_lines.append(f'校验拦截：{iss.message}{q}')

    passed_count = sum(1 for c in val.checks if c.status == 'passed')
    total_checks = len(val.checks)
    if val.status == 'passed':
        summary = f'已生成 {len(mo.intents)} 条业务链，{passed_count}/{total_checks} 项安全校验全部通过'
    elif val.status == 'needs_clarification' or not mo.intents:
        summary = '未识别到有效业务编排需求，请补充终端与业务目标'
    else:
        first_msg = val.issues[0].message if val.issues else '不满足确定性约束'
        summary = f'方案未通过校验，已阻止下发：{first_msg[:50]}'

    details: list[dict[str, Any]] = [{'group': '业务链方案', 'items': chain_lines}]
    if check_lines:
        details.append({'group': f'确定性校验（共 {len(outcome.attempts)} 轮）', 'items': check_lines})
    if issue_lines:
        details.append({'group': '拦截与补充说明', 'items': issue_lines})
    return summary, details, min(1.0, est_bw / 10.0)


class OrchestratorWebBackend:
    """Dashboard `/#agent` 专属 R3 编排后端。"""

    def __init__(
        self,
        *,
        enabled: bool = True,
        traffic_busy_fn: Any = None,
        config_path: Path = DEFAULT_DEEPSEEK_CONFIG,
        saved_dir: Path = SAVED_DIR,
        upload_dir: Path = UPLOAD_DIR,
        builtin_video: Path = DEFAULT_BUILTIN_VIDEO,
        kubeconfig: Path = DEFAULT_KUBECONFIG,
    ) -> None:
        self.enabled = enabled
        self._traffic_busy_fn = traffic_busy_fn
        self.config_path = config_path
        self.saved_dir = saved_dir
        self.upload_dir = upload_dir
        self.builtin_video = builtin_video
        self.kubeconfig = kubeconfig
        self.token = secrets.token_hex(24)
        self.lock = threading.RLock()
        self.jobs: dict[str, dict[str, Any]] = {}
        self.session_job_ids: list[str] = []
        self.active_job_id: str | None = None
        self.saved_records: list[dict[str, Any]] = []
        self.resident_state: dict[str, Any] = {
            'active': False,
            'committedMbps': 0.0,
            'limitMbps': 10.0,
            'policies': [],
            'updatedAt': None,
        }
        self._load_saved_records()

    def close(self) -> None:
        """优雅关闭钩子（当前无需外部长驻子进程清理）。"""
        return None

    def _load_saved_records(self) -> None:
        if not self.saved_dir.is_dir():
            return
        loaded: list[dict[str, Any]] = []
        for path in sorted(self.saved_dir.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:30]:
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(data, dict) and data.get('id'):
                    loaded.append(data)
            except (OSError, ValueError):
                continue
        self.saved_records = loaded

    def _deepseek_configured(self) -> bool:
        try:
            DeepSeekSettings.load(self.config_path if self.config_path.exists() else None)
            return True
        except Exception:
            return False

    def _traffic_busy(self) -> bool:
        if callable(self._traffic_busy_fn):
            try:
                return bool(self._traffic_busy_fn())
            except Exception:
                return False
        return False

    def state(self) -> dict[str, Any]:
        with self.lock:
            active_job = self.jobs.get(self.active_job_id) if self.active_job_id else None
            cluster_busy = bool(
                (active_job and active_job.get('status') == 'running' and active_job.get('mode') == 'live')
                or self._traffic_busy()
            )
            turns = [self._job_public(self.jobs[jid]) for jid in self.session_job_ids if jid in self.jobs]
            return {
                'enabled': self.enabled,
                'configured': self._deepseek_configured(),
                'builtinVideoAvailable': self.builtin_video.is_file(),
                'k8sAvailable': self.enabled and (REPO_ROOT / self.kubeconfig if not self.kubeconfig.is_absolute() else self.kubeconfig).is_file(),
                'clusterBusy': cluster_busy,
                'activeJobId': self.active_job_id,
                'activeJob': self._job_public(active_job) if active_job else None,
                'turns': turns[-12:],
                'resident': dict(self.resident_state),
                'saved': [self._saved_summary(r) for r in self.saved_records],
                'token': self.token,
            }

    @staticmethod
    def _saved_summary(rec: dict[str, Any]) -> dict[str, Any]:
        return {
            'id': rec['id'],
            'title': rec.get('title') or rec.get('modeLabel', '编排记录'),
            'mode': rec.get('mode'),
            'modeLabel': rec.get('modeLabel'),
            'startupMode': rec.get('startupMode'),
            'startupLabel': rec.get('startupLabel'),
            'provider': rec.get('provider'),
            'status': rec.get('status'),
            'passed': rec.get('passed'),
            'elapsedText': rec.get('orchestrationText') or rec.get('elapsedText', '—'),
            'createdAt': rec.get('createdAt'),
            'savedAt': rec.get('savedAt'),
        }

    @staticmethod
    def _job_public(job: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in job.items() if k != 'rawReport'}

    def get_job(self, job_id: str) -> dict[str, Any]:
        if not re.fullmatch(JOB_ID_RE, job_id):
            raise ValueError('任务 ID 格式无效。')
        with self.lock:
            if job_id in self.jobs:
                return self._job_public(self.jobs[job_id])
            for rec in self.saved_records:
                if rec['id'] == job_id:
                    return self._job_public(rec)
        raise KeyError('未找到对应编排记录。')

    def get_report(self, job_id: str) -> dict[str, Any]:
        if not re.fullmatch(JOB_ID_RE, job_id):
            raise ValueError('任务 ID 格式无效。')
        with self.lock:
            target = self.jobs.get(job_id) or next((r for r in self.saved_records if r['id'] == job_id), None)
        if target is None:
            raise KeyError('未找到对应编排报告。')
        return target.get('rawReport') or self._job_public(target)

    def save_job(self, job_id: str) -> dict[str, Any]:
        if not re.fullmatch(JOB_ID_RE, job_id):
            raise ValueError('任务 ID 格式无效。')
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                existing = next((r for r in self.saved_records if r['id'] == job_id), None)
                if existing is not None:
                    return {'saved': True, 'record': self._saved_summary(existing)}
                raise KeyError('未找到对应编排任务。')
            if job['status'] == 'running':
                raise RuntimeError('任务仍在运行，完成后才可保存。')
            record = dict(job, saved=True, savedAt=_utc_now())
            self.saved_dir.mkdir(parents=True, exist_ok=True)
            (self.saved_dir / f'{job_id}.json').write_text(
                json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8'
            )
            job['saved'] = True
            job['savedAt'] = record['savedAt']
            self.saved_records = [r for r in self.saved_records if r['id'] != job_id]
            self.saved_records.insert(0, record)
            self.saved_records = self.saved_records[:30]
            return {'saved': True, 'record': self._saved_summary(record)}

    def upload_video(self, filename: str, content: bytes) -> dict[str, Any]:
        if not filename or not filename.lower().endswith('.mp4'):
            raise ValueError('仅支持上传 .mp4 视频文件。')
        if not 1 <= len(content) <= MAX_VIDEO_BYTES:
            raise ValueError('视频文件大小须在 1 字节至 20 MB 之间。')
        if b'ftyp' not in content[:64]:
            raise ValueError('文件内容不是有效的 MP4 容器格式。')
        upload_id = uuid4().hex[:16]
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r'[^A-Za-z0-9._\-\u4e00-\u9fff]', '_', Path(filename).name)[:80]
        dest = self.upload_dir / f'{upload_id}.mp4'
        dest.write_bytes(content)
        return {'uploadId': upload_id, 'filename': safe_name, 'sizeBytes': len(content)}

    def start_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError('请求体必须为 JSON 对象。')
        allowed_keys = {'messages', 'mode', 'provider', 'measureSeconds', 'includeVideo', 'videoSource', 'videoUploadId', 'autoRecover'}
        extra = set(payload) - allowed_keys
        if extra:
            raise ValueError(f'存在不支持的参数：{sorted(extra)}')

        raw_msgs = payload.get('messages')
        if not isinstance(raw_msgs, list) or not 1 <= len(raw_msgs) <= 6:
            raise ValueError('请输入 1–6 条业务需求。')
        messages = [str(m).strip() for m in raw_msgs if str(m).strip()]
        if not messages or any(len(m) > 2000 for m in messages):
            raise ValueError('每条业务需求不能为空且不超过 2000 字。')

        mode = str(payload.get('mode', 'plan'))
        if mode not in ('plan', 'dry_run', 'live'):
            raise ValueError('运行模式须为 plan、dry_run 或 live。')

        provider = str(payload.get('provider', 'deepseek'))
        if provider not in ('deepseek', 'rule'):
            raise ValueError('规划引擎须为 deepseek 或 rule。')

        measure_seconds = int(payload.get('measureSeconds', 8 if mode == 'live' else 0))
        if measure_seconds not in (0,) and not (4 <= measure_seconds <= 30):
            raise ValueError('测速时长须为 0 或 4–30 秒。')

        include_video = bool(payload.get('includeVideo', False))
        video_source = str(payload.get('videoSource', 'builtin'))
        video_upload_id = payload.get('videoUploadId')

        video_path: Path | None = None
        if mode == 'live' and include_video:
            if video_source == 'upload':
                if not isinstance(video_upload_id, str) or not re.fullmatch(r'[a-f0-9]{16}', video_upload_id):
                    raise ValueError('请先上传有效的 MP4 视频文件。')
                candidate = self.upload_dir / f'{video_upload_id}.mp4'
                if not candidate.is_file():
                    raise ValueError('上传的视频文件不存在或已清理，请重新上传。')
                video_path = candidate
            else:
                if not self.builtin_video.is_file():
                    raise ValueError('内置视频样本缺失，请选择本地上传 MP4。')
                video_path = self.builtin_video

        with self.lock:
            if mode == 'live':
                if not self.enabled:
                    raise RuntimeError('归档回放模式禁止集群落实操作。')
                if self._traffic_busy():
                    raise RuntimeError('当前流量实验正在占用集群，请等待结束后再执行集群落实。')
            if self.active_job_id and self.jobs[self.active_job_id]['status'] == 'running':
                raise RuntimeError('当前已有编排任务正在运行，请等待完成。')

            if provider == 'deepseek' and not self._deepseek_configured():
                raise RuntimeError(f'本机未配置 DeepSeek 密钥（{self.config_path} 或 DEEPSEEK_API_KEY）。')

            auto_recover = bool(payload.get('autoRecover', False))
            job_id = uuid4().hex[:16]
            title_hint = messages[0][:24] + ('…' if len(messages[0]) > 24 else '')
            job: dict[str, Any] = {
                'id': job_id,
                'turnIndex': len(self.session_job_ids) + 1,
                'title': f'{title_hint} · {MODE_LABELS[mode]}',
                'messages': messages,
                'mode': mode,
                'modeLabel': MODE_LABELS[mode],
                'startupMode': mode if mode != 'live' else None,
                'startupLabel': _startup_label(mode if mode != 'live' else None),
                'provider': provider,
                'status': 'running',
                'passed': None,
                'phase': 'decision',
                'topoLoad': 0.0,
                'topoMetrics': {},
                'dualFlow': len(messages) > 1 or ('UE2' in ' '.join(messages).upper()),
                'stages': _blank_stages(),
                'replan': _blank_replan(),
                'callFlow': {'lanes': CALL_FLOW_LANES, 'steps': [], 'stopClockMs': None},
                'postVerification': {
                    'enabled': bool(mode == 'live' and (measure_seconds > 0 or video_path is not None)),
                    'status': 'idle',
                    'items': [],
                    'iperfMs': 0.0,
                    'videoMs': 0.0,
                    'cleanupMs': 0.0,
                },
                'retentionState': 'no_mutation' if mode != 'live' else ('auto_reset' if auto_recover else 'running'),
                'orchestrationLocked': False,
                'orchestrationMs': None,
                'orchestrationText': '计时中…',
                'elapsedMs': None,
                'elapsedText': '进行中',
                'error': None,
                'summaryLines': [],
                'saved': False,
                'createdAt': _utc_now(),
                'finishedAt': None,
                'rawReport': None,
            }
            self.jobs[job_id] = job
            self.session_job_ids.append(job_id)
            self.active_job_id = job_id

        worker = threading.Thread(
            target=self._run_worker,
            args=(job_id, messages, mode, provider, measure_seconds, video_path, auto_recover),
            daemon=True,
        )
        worker.start()
        return self._job_public(job)

    def _update_stage(
        self,
        job_id: str,
        stage_id: str,
        *,
        status: str,
        summary: str,
        elapsed_ms: float | None = None,
        details: list[dict[str, Any]] | None = None,
        phase: str | None = None,
        topo_load: float | None = None,
    ) -> None:
        with self.lock:
            job = self.jobs[job_id]
            if phase is not None:
                job['phase'] = phase
            if topo_load is not None:
                job['topoLoad'] = topo_load
            for st in job['stages']:
                if st['id'] == stage_id:
                    st['status'] = status
                    st['summary'] = summary
                    if elapsed_ms is not None:
                        st['elapsedMs'] = round(elapsed_ms, 2)
                    if details is not None:
                        st['details'] = details
                    break

    def _run_worker(
        self,
        job_id: str,
        messages: list[str],
        mode: str,
        provider_name: str,
        measure_seconds: int,
        video_path: Path | None,
        auto_recover: bool = False,
    ) -> None:
        t0 = time.perf_counter()
        try:
            if mode == 'live':
                self._run_live(job_id, messages, provider_name, measure_seconds, video_path, auto_recover, t0)
            else:
                self._run_non_live(job_id, messages, mode, provider_name, t0)
        except Exception as exc:
            total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            with self.lock:
                job = self.jobs[job_id]
                if job['status'] == 'running':
                    orch_ms = job['orchestrationMs'] if job.get('orchestrationLocked') and job.get('orchestrationMs') is not None else total_ms
                    job['status'] = 'failed'
                    job['passed'] = False
                    job['phase'] = 'blocked'
                    job['error'] = str(exc)[:600]
                    job['orchestrationMs'] = orch_ms
                    job['orchestrationText'] = _fmt_ms(orch_ms)
                    job['elapsedMs'] = orch_ms
                    job['elapsedText'] = _fmt_ms(orch_ms)
                    job['retentionState'] = 'no_mutation'
                    job['finishedAt'] = _utc_now()
                    job['summaryLines'] = [f'执行中断：{str(exc)[:180]}']
                    job['rawReport'] = {
                        'job_id': job_id,
                        'mode': mode,
                        'provider': provider_name,
                        'messages': messages,
                        'passed': False,
                        'error': str(exc)[:1000],
                        'elapsed_ms': orch_ms,
                    }
        finally:
            with self.lock:
                if self.active_job_id == job_id:
                    self.active_job_id = None

    def _make_provider(self, provider_name: str) -> Any:
        if provider_name == 'deepseek':
            cfg = self.config_path if self.config_path.exists() else None
            return DeepSeekPlanner(DeepSeekSettings.load(cfg))
        return RuleBaselinePlanner()

    @staticmethod
    def _split_plan_and_check_details(
        outcome: PlanningOutcome,
        obs_ms: float,
        p_sum: str,
        p_det: list[dict[str, Any]],
    ) -> tuple[str, list[dict[str, Any]], str, list[dict[str, Any]], dict[str, Any], float]:
        pl_sum, pl_det, est_load = _format_plan_details(outcome)
        chain_boxes = [g for g in pl_det if g['group'] == '业务链方案']
        check_boxes = [g for g in pl_det if g['group'] != '业务链方案']

        dec_sub = {
            'group': '编排决策子项耗时',
            'items': [
                f'环境感知（节点、功能与带宽余量）：{_fmt_ms(obs_ms)}（{obs_ms:.2f} ms）',
                f'首轮方案生成与规范化：{_fmt_ms(outcome.initial_planning_ms)}（{outcome.initial_planning_ms:.2f} ms）',
                f'环境摘要：{p_sum}',
            ],
        }
        dec_sum = f'已提取 {len(outcome.proposal.model_output.intents)} 项意图（感知 {_fmt_ms(obs_ms)} + 决策 {_fmt_ms(outcome.initial_planning_ms)}）'
        dec_details = [dec_sub] + chain_boxes + p_det

        passed_count = sum(1 for c in outcome.validation.checks if c.status == 'passed')
        total_checks = len(outcome.validation.checks)
        if outcome.validation.status == 'passed':
            val_sum = f'{passed_count}/{total_checks} 项确定性约束全部通过'
        else:
            val_sum = pl_sum

        replan_info = _blank_replan()
        if outcome.replan_triggered:
            replan_lines = [
                f'第 {a.round_index} 轮返工：规划 {a.propose_ms:.2f} ms + 校验 {a.validate_ms:.2f} ms → {a.status}（问题数 {a.issue_count}）'
                for a in outcome.attempts[1:]
            ]
            replan_info = {
                'triggered': True,
                'rounds': outcome.replan_rounds,
                'elapsedMs': outcome.replan_ms,
                'elapsedText': _fmt_ms(outcome.replan_ms),
                'summary': f'首轮存在结构冲突，独立执行 {outcome.replan_rounds} 轮局部重规划（耗时 {_fmt_ms(outcome.replan_ms)}，未混入①②）',
                'details': [{'group': '独立重规划明细', 'items': replan_lines}],
            }
        return dec_sum, dec_details, val_sum, check_boxes, replan_info, est_load

    @staticmethod
    def _build_call_flow(
        *,
        mode: str,
        startup_mode: str | None,
        stages: list[dict[str, Any]],
        replan: dict[str, Any],
        orchestration_ms: float | None,
        raw_summary: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        stage_map = {s['id']: s for s in stages}
        raw = raw_summary or {}
        live_exec = raw.get('live_execution') or {}
        k8s_acts = raw.get('k8s_lifecycle') or []
        steps: list[dict[str, Any]] = []

        s1 = stage_map['decision']
        steps.append({
            'id': 'cf-decision',
            'stageIndex': '①',
            'stageId': 'decision',
            'from': 'agent',
            'to': 'agent',
            'kind': 'self',
            'protocol': 'Perception + LLM/Rule',
            'title': '编排决策（环境感知 + 首轮方案生成）',
            'subtitle': s1.get('summary') or '解析需求并生成服务功能链',
            'elapsedMs': s1.get('elapsedMs'),
            'status': s1.get('status', 'idle'),
            'evidence': {
                'title': '① 编排决策证据',
                'badge': _fmt_ms(s1.get('elapsedMs')),
                'rows': [
                    f"观测快照引用：{raw.get('observation_ref') or '离线拓扑快照'}",
                    f"能力目录引用：{raw.get('catalog_ref') or 'r3-function-catalog-v1'}",
                    f"生成方案引用：{raw.get('proposal_ref') or '待生成'}",
                ],
                'details': s1.get('details') or [],
            },
        })

        s2 = stage_map['validate']
        steps.append({
            'id': 'cf-validate',
            'stageIndex': '②',
            'stageId': 'validate',
            'from': 'agent',
            'to': 'agent',
            'kind': 'self',
            'protocol': 'Deterministic Gate (6 Rules)',
            'title': '下发前确定性安全校验',
            'subtitle': s2.get('summary') or '核验容量预算、拓扑依赖与来源绑定',
            'elapsedMs': s2.get('elapsedMs'),
            'status': s2.get('status', 'idle'),
            'evidence': {
                'title': '② 下发前校验回执',
                'badge': _fmt_ms(s2.get('elapsedMs')),
                'rows': [
                    f"校验回执引用：{raw.get('validation_ref') or 'r3-deterministic-validator-v1'}",
                    f"校验结论：{raw.get('validation_status') or s2.get('status')}",
                    f"可执行意图：{', '.join(raw.get('preparation_intent_keys') or []) or '无（离线或拦截）'}",
                ],
                'details': s2.get('details') or [],
            },
        })

        if replan.get('triggered'):
            steps.append({
                'id': 'cf-replan',
                'stageIndex': '↳',
                'stageId': 'replan',
                'from': 'agent',
                'to': 'agent',
                'kind': 'replan',
                'protocol': f"Local Repair ({replan.get('rounds', 1)} 轮)",
                'title': '局部重规划（独立单列计时）',
                'subtitle': replan.get('summary') or '有界冲突修正',
                'elapsedMs': replan.get('elapsedMs'),
                'status': 'done',
                'evidence': {
                    'title': '局部重规划返工记录',
                    'badge': _fmt_ms(replan.get('elapsedMs')),
                    'rows': ['该耗时单独记录，未混入首轮「① 编排决策」与「② 下发前校验」。'],
                    'details': replan.get('details') or [],
                },
            })

        s3 = stage_map['dispatch']
        steps.append({
            'id': 'cf-dispatch',
            'stageIndex': '③',
            'stageId': 'dispatch',
            'from': 'agent',
            'to': 'k8s',
            'kind': 'call',
            'protocol': 'DAG + K8s AppsV1 PATCH' if mode == 'live' else 'DAG Translation',
            'title': '编排指令转译与下发',
            'subtitle': s3.get('summary') or '展开依赖波次并提交目标状态',
            'elapsedMs': s3.get('elapsedMs'),
            'status': s3.get('status', 'idle'),
            'evidence': {
                'title': '③ 下发波次与控制载荷',
                'badge': _fmt_ms(s3.get('elapsedMs')),
                'rows': [
                    f"执行操作号：{live_exec.get('operation_id') or '离线仿真'}",
                    f"拓扑波次数：{len(raw.get('dag_waves') or [])} 波次",
                ],
                'details': s3.get('details') or [],
            },
        })

        s4 = stage_map['container']
        k8s_rows = [
            f"{a.get('deployment')} ({a.get('kind')})：{a.get('action')} @ {NODE_LABELS.get(a.get('target_node') or '', a.get('target_node') or '—')} · Pod IP {a.get('pod_ip') or '—'}"
            for a in k8s_acts
        ]
        steps.append({
            'id': 'cf-container',
            'stageIndex': '④',
            'stageId': 'container',
            'from': 'k8s',
            'to': 'agent',
            'kind': 'return',
            'protocol': 'Pod Readiness (0→1)' if startup_mode == 'cold_start' else 'Warm Pod Hit (1/1)',
            'title': f"拉镜像或复用 · {_startup_label(startup_mode)}",
            'subtitle': s4.get('summary') or '功能实例容器就绪确认',
            'elapsedMs': s4.get('elapsedMs'),
            'status': s4.get('status', 'idle'),
            'badge': _startup_label(startup_mode),
            'evidence': {
                'title': '④ 动态容器实例生命周期证据',
                'badge': _startup_label(startup_mode),
                'rows': k8s_rows or ['无动态容器扩缩容动作（离线模式或沿用宿主机常驻实例）'],
                'details': s4.get('details') or [],
            },
        })

        s5 = stage_map['policy']
        steer_checks = live_exec.get('steer_checks') or []
        qos_steps = live_exec.get('steps') or []
        pol_rows = [
            f"引导网关 {sc.get('gateway_instance')} → 目标域 {sc.get('target_location')} ({sc.get('data_endpoint')})"
            for sc in steer_checks
        ] + [
            f"原生保障 {st.get('slot', '').upper()} ({st.get('policy_action', 'created')})：min={st.get('min_mbps')} / max={st.get('max_mbps')} Mbps → UPF 队列 {st.get('class_id') or '已绑定'}"
            for st in qos_steps
        ]
        steps.append({
            'id': 'cf-policy',
            'stageIndex': '⑤',
            'stageId': 'policy',
            'from': 'agent',
            'to': 'upf',
            'via': ['steer', 'pcf_smf'],
            'kind': 'call',
            'protocol': 'HTTP 健康检查 + N5/N4 PFCP',
            'title': '配置业务参数',
            'subtitle': s5.get('summary') or '配置 UE 下行带宽',
            'elapsedMs': s5.get('elapsedMs'),
            'status': s5.get('status', 'idle'),
            'evidence': {
                'title': '⑤ 参数配置证据',
                'badge': _fmt_ms(s5.get('elapsedMs')),
                'rows': pol_rows or ['未对真实 UPF 写入策略'],
                'details': s5.get('details') or [],
            },
        })

        s6 = stage_map['effective']
        eff_classes = live_exec.get('effective_classes') or live_exec.get('after_classes') or []
        committed_k = live_exec.get('committed_kbps')
        headroom_k = live_exec.get('headroom_kbps')
        eff_rows = []
        if eff_classes:
            eff_rows.append(f"UPF 生效 HTB 队列：{', '.join(eff_classes)}")
        if committed_k is not None and headroom_k is not None:
            eff_rows.append(f"UPF 共享根预算：已占 {committed_k / 1000.0:.2f} Mbps / 剩余 {headroom_k / 1000.0:.2f} Mbps")
        for st in qos_steps:
            eff_rows.append(f"{st.get('slot', '').upper()} 策略回执：{st.get('policy_ref') or '已核验'} · installed={st.get('verified_installed')}")
        steps.append({
            'id': 'cf-effective',
            'stageIndex': '⑥',
            'stageId': 'effective',
            'from': 'upf',
            'to': 'agent',
            'via': ['k8s', 'steer'],
            'kind': 'return',
            'protocol': 'Read-only State & HTB Verify',
            'title': '配置集群生效核验（到达 T_end 停表）',
            'subtitle': s6.get('summary') or '确认容器、路由与 UPF 队列均已生效',
            'elapsedMs': s6.get('elapsedMs'),
            'status': s6.get('status', 'idle'),
            'evidence': {
                'title': '⑥ 配置生效核验与 T_end 停表证据',
                'badge': _fmt_ms(s6.get('elapsedMs')),
                'rows': eff_rows or ['离线模式配置闭环核对完成'],
                'details': s6.get('details') or [],
            },
        })

        return {
            'lanes': CALL_FLOW_LANES,
            'steps': steps,
            'stopClockMs': orchestration_ms,
            'stopClockText': _fmt_ms(orchestration_ms),
        }

    def _run_non_live(
        self,
        job_id: str,
        messages: list[str],
        mode: str,
        provider_name: str,
        t0: float,
    ) -> None:
        # ① 编排决策（感知 + 首轮方案生成） & ② 下发前校验
        self._update_stage(job_id, 'decision', status='running', summary='正在读取拓扑状态并生成编排方案…', phase='decision')
        t_obs = time.perf_counter()
        source_label = '离线标准拓扑快照'
        if mode == 'plan' and self.enabled:
            try:
                snapshot, catalog = ClusterPerceptor().observe()
                source_label = '真实三节点集群实时采集'
            except Exception:
                snapshot, catalog = _default_fixture_snapshot(), build_r3_catalog()
                source_label = '集群离线，已降级为标准拓扑快照'
        else:
            snapshot, catalog = _default_fixture_snapshot(), build_r3_catalog()
        obs_ms = round((time.perf_counter() - t_obs) * 1000.0, 2)
        p_sum, p_det = _format_perception_details(snapshot, source_label)

        msgs = tuple(UserMessageRecord(id=f'm{i}', text=t) for i, t in enumerate(messages, start=1))
        intent_in = IntentInput(
            input_ref=make_ref('r3-intent-in', {'messages': messages}),
            session_id=f'web-{job_id}',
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
        outcome = plan_with_repair(model_in, self._make_provider(provider_name))
        dec_ms = round(obs_ms + outcome.initial_planning_ms, 2)
        val_ms = outcome.pre_dispatch_validation_ms
        dec_sum, dec_det, val_sum, val_det, replan_info, est_load = self._split_plan_and_check_details(outcome, obs_ms, p_sum, p_det)
        val_ok = outcome.validation.status == 'passed' and bool(outcome.proposal.model_output.intents)

        self._update_stage(job_id, 'decision', status='done', summary=dec_sum, elapsed_ms=dec_ms, details=dec_det)
        with self.lock:
            self.jobs[job_id]['replan'] = replan_info

        if not val_ok:
            self._update_stage(
                job_id, 'validate', status='fail', summary=val_sum, elapsed_ms=val_ms, details=val_det,
                phase='blocked', topo_load=1.0 if any('capacity' in i.key or '预算' in i.message or '容量' in i.message for i in outcome.validation.issues) else 0.0,
            )
            for sid in ('dispatch', 'container', 'policy', 'effective'):
                self._update_stage(job_id, sid, status='skip', summary='校验未通过，已阻止下发')
            orch_ms = round(dec_ms + val_ms + float(replan_info['elapsedMs']), 2)
            with self.lock:
                job = self.jobs[job_id]
                job['status'] = 'blocked'
                job['passed'] = False
                job['orchestrationLocked'] = True
                job['orchestrationMs'] = orch_ms
                job['orchestrationText'] = _fmt_ms(orch_ms)
                job['elapsedMs'] = orch_ms
                job['elapsedText'] = _fmt_ms(orch_ms)
                job['finishedAt'] = _utc_now()
                job['summaryLines'] = [val_sum, '集群未做任何变更。']
                job['callFlow'] = self._build_call_flow(mode=mode, startup_mode=mode, stages=job['stages'], replan=replan_info, orchestration_ms=orch_ms)
                job['rawReport'] = {
                    'job_id': job_id,
                    'mode': mode,
                    'provider': provider_name,
                    'messages': messages,
                    'validation_status': outcome.validation.status,
                    'passed': False,
                    'issues': [i.model_dump(mode='json') for i in outcome.validation.issues],
                    'unresolved': [u.model_dump(mode='json') for u in outcome.proposal.model_output.unresolved],
                    'elapsed_ms': orch_ms,
                }
            return

        self._update_stage(job_id, 'validate', status='done', summary=val_sum, elapsed_ms=val_ms, details=val_det, topo_load=est_load)

        if mode == 'plan':
            for sid in ('dispatch', 'container', 'policy', 'effective'):
                self._update_stage(job_id, sid, status='skip', summary='方案确定模式，不触碰集群', phase='idle')
            orch_ms = round(dec_ms + val_ms + float(replan_info['elapsedMs']), 2)
            with self.lock:
                job = self.jobs[job_id]
                job['status'] = 'completed'
                job['passed'] = True
                job['phase'] = 'idle'
                job['orchestrationLocked'] = True
                job['orchestrationMs'] = orch_ms
                job['orchestrationText'] = _fmt_ms(orch_ms)
                job['elapsedMs'] = orch_ms
                job['elapsedText'] = _fmt_ms(orch_ms)
                job['finishedAt'] = _utc_now()
                job['summaryLines'] = [dec_sum, val_sum, f'编排合计：{_fmt_ms(orch_ms)}（未触碰集群）']
                job['callFlow'] = self._build_call_flow(
                    mode='plan', startup_mode='plan', stages=job['stages'], replan=replan_info, orchestration_ms=orch_ms,
                    raw_summary={'observation_ref': snapshot.ref, 'catalog_ref': catalog.ref, 'proposal_ref': outcome.proposal.ref, 'validation_ref': outcome.validation.ref, 'validation_status': outcome.validation.status},
                )
                job['rawReport'] = {
                    'job_id': job_id,
                    'mode': 'plan',
                    'provider': provider_name,
                    'messages': messages,
                    'passed': True,
                    'proposal': outcome.proposal.model_dump(mode='json'),
                    'validation': outcome.validation.model_dump(mode='json'),
                    'elapsed_ms': orch_ms,
                }
            return

        # 离线演练（dry_run）：按 6 段映射内存仿真执行
        self._update_stage(job_id, 'dispatch', status='running', summary='正在展开依赖波次并演练下发…', phase='dispatch', topo_load=est_load)
        t_disp = time.perf_counter()
        adapter = DryRunFunctionAdapter()
        op_snapshot = execute_proposal(outcome.proposal, outcome.validation, catalog, adapter, origin_kind='controlled_test')
        disp_ms = round((time.perf_counter() - t_disp) * 1000.0, 2)
        wave_lines = [
            f"第 {t.wave_index + 1} 波次 · {NF_LABELS.get(t.function_id, t.function_id)}（{'成功' if t.status == 'succeeded' else t.status}）"
            for t in op_snapshot.tasks
        ]
        self._update_stage(
            job_id, 'dispatch', status='done',
            summary=f'离线展开并演练 {len(op_snapshot.tasks)} 项编排指令',
            elapsed_ms=disp_ms,
            details=[{'group': '调度波次（内存仿真）', 'items': wave_lines}],
        )
        self._update_stage(
            job_id, 'container', status='done',
            summary='离线仿真实例就绪（无真实 K8s 容器扩缩容）',
            elapsed_ms=0.0,
            details=[{'group': '演练说明', 'items': ['离线演练不触发真实 Pod 拉起，容器阶段记 0.00 s。']}],
        )
        self._update_stage(
            job_id, 'policy', status='done',
            summary=f'仿真生成 {len(op_snapshot.changes)} 项路由与带宽策略变更',
            elapsed_ms=0.0,
            details=[{'group': '仿真变更记录', 'items': [f'{c.function_id} ({c.service_id}) → {c.resource_ref}' for c in op_snapshot.changes] or ['无写变更']}],
        )

        t_eff = time.perf_counter()
        recovery = recover_operation(op_snapshot, adapter)
        eff_ms = round((time.perf_counter() - t_eff) * 1000.0, 2)
        self._update_stage(
            job_id, 'effective', status='done',
            summary=f'仿真回执与逆序回收校验通过（{len(op_snapshot.changes)} 项）',
            elapsed_ms=eff_ms,
            details=[{'group': '生效与回滚演练', 'items': [f'回滚校验状态：{recovery.status}', f'变更闭环项：{len(op_snapshot.changes)} 项']}],
            phase='idle',
            topo_load=0.0,
        )

        orch_ms = round(dec_ms + val_ms + float(replan_info['elapsedMs']) + disp_ms + eff_ms, 2)
        with self.lock:
            job = self.jobs[job_id]
            job['status'] = 'completed'
            job['passed'] = True
            job['phase'] = 'idle'
            job['orchestrationLocked'] = True
            job['orchestrationMs'] = orch_ms
            job['orchestrationText'] = _fmt_ms(orch_ms)
            job['elapsedMs'] = orch_ms
            job['elapsedText'] = _fmt_ms(orch_ms)
            job['finishedAt'] = _utc_now()
            job['summaryLines'] = [dec_sum, f'离线演练 {len(op_snapshot.tasks)} 项任务与逆序回滚全部通过', f'编排合计：{_fmt_ms(orch_ms)}']
            job['callFlow'] = self._build_call_flow(
                mode='dry_run', startup_mode='dry_run', stages=job['stages'], replan=replan_info, orchestration_ms=orch_ms,
                raw_summary={'observation_ref': snapshot.ref, 'catalog_ref': catalog.ref, 'proposal_ref': outcome.proposal.ref, 'validation_ref': outcome.validation.ref, 'validation_status': outcome.validation.status},
            )
            job['rawReport'] = {
                'job_id': job_id,
                'mode': 'dry_run',
                'provider': provider_name,
                'messages': messages,
                'passed': True,
                'operation': op_snapshot.model_dump(mode='json'),
                'recovery': recovery.model_dump(mode='json'),
                'elapsed_ms': orch_ms,
            }

    def _record_signal(self, job_id, row):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is not None:
                job['controlSignals'] = [*job.get('controlSignals', []), dict(row, seenAt=_utc_now())][-180:]

    def _run_live(
        self,
        job_id: str,
        messages: list[str],
        provider_name: str,
        measure_seconds: int,
        video_path: Path | None,
        auto_recover: bool,
        t0: float,
    ) -> None:
        plan_blocked = False
        blocked_summary = ''
        last_p_sum = ''
        last_p_det: list[dict[str, Any]] = []
        last_obs_ms = 0.0

        def on_progress(event: str, payload: dict[str, Any]) -> None:
            nonlocal plan_blocked, blocked_summary, last_p_sum, last_p_det, last_obs_ms
            if event == 'control_signal':
                self._record_signal(job_id, payload)
            elif event == 'perceiving':
                self._update_stage(job_id, 'decision', status='running', summary='正在采集三节点与功能状态并生成方案…', phase='decision')
            elif event == 'perceived':
                last_obs_ms = float(payload.get('obs_ms') or 0.0)
                last_p_sum, last_p_det = _format_perception_details(payload['snapshot'], '真实三节点集群实时采集')
                self._update_stage(job_id, 'decision', status='running', summary=f'环境感知完成（{_fmt_ms(last_obs_ms)}），正在生成编排方案…', phase='decision')
            elif event == 'planned':
                outcome: PlanningOutcome = payload['outcome']
                dec_ms = float(payload.get('orchestration_decision_ms') or round(last_obs_ms + outcome.initial_planning_ms, 2))
                val_ms = float(payload.get('pre_dispatch_validation_ms') or outcome.pre_dispatch_validation_ms)
                dec_sum, dec_det, val_sum, val_det, replan_info, est_load = self._split_plan_and_check_details(outcome, last_obs_ms, last_p_sum, last_p_det)
                self._update_stage(job_id, 'decision', status='done', summary=dec_sum, elapsed_ms=dec_ms, details=dec_det)
                with self.lock:
                    self.jobs[job_id]['replan'] = replan_info

                ok = outcome.validation.status == 'passed' and bool(outcome.validation.preparation_intent_keys)
                if ok:
                    with self.lock:
                        self.jobs[job_id]['serviceChains'] = _service_chains(outcome)
                    self._update_stage(job_id, 'validate', status='done', summary=val_sum, elapsed_ms=val_ms, details=val_det, topo_load=est_load)
                    self._update_stage(job_id, 'dispatch', status='running', summary='正在转译 DAG 波次并向 K8s 提交调度请求…', phase='dispatch')
                else:
                    plan_blocked = True
                    blocked_summary = val_sum
                    self._update_stage(
                        job_id, 'validate', status='fail', summary=val_sum, elapsed_ms=val_ms, details=val_det,
                        phase='blocked', topo_load=1.0 if any('capacity' in i.key or '预算' in i.message or '容量' in i.message for i in outcome.validation.issues) else 0.0,
                    )
                    for sid in ('dispatch', 'container', 'policy', 'effective'):
                        self._update_stage(job_id, sid, status='skip', summary='安全校验未通过，已阻止下发')
            elif event == 'dispatched':
                sm = str(payload.get('startup_mode') or 'reuse')
                disp_k8s = payload.get('dispatched_k8s') or {}
                patched = [v['deployment'] for v in disp_k8s.values() if v.get('patched')]
                d_sum = (
                    f"已提交 {len(patched)} 个动态容器拉起指令（{', '.join(patched)}）"
                    if patched else f"已转译 {len(payload.get('waves') or [])} 个执行波次（命中就绪容器，零扩容请求）"
                )
                with self.lock:
                    self.jobs[job_id]['startupMode'] = sm
                    self.jobs[job_id]['startupLabel'] = _startup_label(sm)
                self._update_stage(job_id, 'dispatch', status='done', summary=d_sum, elapsed_ms=float(payload.get('dispatch_ms') or 0.0))
            elif event == 'awaiting_containers':
                sm = str(payload.get('startup_mode') or 'reuse')
                msg = '正在从 0 副本冷启动拉起目标容器至 Ready…' if sm == 'cold_start' else '正在核对运行中热容器就绪状态…'
                self._update_stage(job_id, 'container', status='running', summary=msg, phase='container')
            elif event == 'containers_ready':
                sm = str(payload.get('startup_mode') or 'reuse')
                acts = payload.get('k8s_actions') or []
                c_items = [
                    f"{a.get('deployment')}：{_startup_label('cold_start' if a.get('action') != 'reused' else 'reuse')} @ {NODE_LABELS.get(a.get('target_node') or '', a.get('target_node') or '—')}（Pod IP {a.get('pod_ip') or '—'}）"
                    for a in acts
                ]
                c_sum = (
                    f"冷启动完成：{len(acts)} 类动态容器已从 0 拉起就绪"
                    if sm == 'cold_start' else f"实例热复用：{len(acts) or 3} 类目标功能容器直接命中就绪态"
                )
                self._update_stage(
                    job_id, 'container', status='done', summary=c_sum,
                    elapsed_ms=float(payload.get('image_or_reuse_ms') or 0.0),
                    details=[{'group': 'K8s 动态容器状态', 'items': c_items or ['使用就绪运行实例']}],
                )
            elif event == 'executing':
                self._update_stage(job_id, 'policy', status='running', summary='正在配置 UE 下行带宽…', phase='policy')
            elif event == 'measuring':
                lr = payload.get('live_result') or {}
                pol_ms = float(payload.get('policy_adjust_ms') or 0.0)
                eff_ms = float(payload.get('config_effective_ms') or 0.0)
                orch_total = float(payload.get('orchestration_total_ms') or 0.0)
                if lr.get('ok', True):
                    self._update_stage(job_id, 'policy', status='done', summary='UE 下行带宽配置完成', elapsed_ms=pol_ms)
                    self._update_stage(job_id, 'effective', status='done', summary=f'集群只读核验生效，已达 T_end 停表（合计 {_fmt_ms(orch_total)}）', elapsed_ms=eff_ms, phase='post_verify')
                    with self.lock:
                        job = self.jobs[job_id]
                        job['orchestrationLocked'] = True
                        job['orchestrationMs'] = orch_total
                        job['orchestrationText'] = _fmt_ms(orch_total)
                        job['elapsedMs'] = orch_total
                        job['elapsedText'] = _fmt_ms(orch_total)
                        if job['postVerification']['enabled']:
                            job['postVerification']['status'] = 'running'
                else:
                    errs = [str(e) for e in (lr.get('errors') or []) if e]
                    err_hint = errs[0][:100] if errs else '策略写入或生效核验未通过'
                    self._update_stage(job_id, 'policy', status='fail', summary=f'带宽保障配置异常：{err_hint}', elapsed_ms=pol_ms)
                    self._update_stage(job_id, 'effective', status='fail', summary='未通过生效核验', elapsed_ms=eff_ms)

        k8s_drv: K8sRuntimeDriver | None = None
        if self.enabled:
            cfg_p = self.kubeconfig if self.kubeconfig.is_absolute() else (REPO_ROOT / self.kubeconfig)
            if cfg_p.is_file():
                try:
                    k8s_drv = K8sRuntimeDriver(kubeconfig_path=cfg_p)
                except Exception:
                    k8s_drv = None

        try:
            evidence_dir = WORK_DIR / 'agent-live-evidence' / job_id
            summary = run_live_agent_chain(
                messages,
                provider_name=provider_name,
                config_path=self.config_path,
                auto_recover=auto_recover,
                measure_seconds=measure_seconds,
                video_sample_path=video_path,
                evidence_dir=evidence_dir,
                k8s_driver=k8s_drv,
                on_progress=on_progress,
            )
        except RuntimeError as exc:
            if plan_blocked:
                with self.lock:
                    job = self.jobs[job_id]
                    dec_e = next((s['elapsedMs'] or 0.0 for s in job['stages'] if s['id'] == 'decision'), 0.0)
                    val_e = next((s['elapsedMs'] or 0.0 for s in job['stages'] if s['id'] == 'validate'), 0.0)
                    rep_e = float((job.get('replan') or {}).get('elapsedMs') or 0.0)
                    orch_ms = round(dec_e + val_e + rep_e, 2) or round((time.perf_counter() - t0) * 1000.0, 2)
                    job['status'] = 'blocked'
                    job['passed'] = False
                    job['retentionState'] = 'no_mutation'
                    job['orchestrationLocked'] = True
                    job['orchestrationMs'] = orch_ms
                    job['orchestrationText'] = _fmt_ms(orch_ms)
                    job['elapsedMs'] = orch_ms
                    job['elapsedText'] = _fmt_ms(orch_ms)
                    job['finishedAt'] = _utc_now()
                    job['summaryLines'] = [blocked_summary, '集群未做任何变更。']
                    job['callFlow'] = self._build_call_flow(mode='live', startup_mode='plan', stages=job['stages'], replan=job['replan'], orchestration_ms=orch_ms)
                    job['rawReport'] = {'job_id': job_id, 'mode': 'live', 'provider': provider_name, 'messages': messages, 'passed': False, 'reason': str(exc)[:800]}
                return
            raise

        timings = summary.get('timings_ms') or {}
        ot = summary.get('orchestration_timing') or {}
        stages_ms = ot.get('stages_ms') or {}
        live_exec = summary.get('live_execution') or {}
        live_ok = bool(live_exec.get('ok'))
        policy_ok = bool(live_exec['policy_ok']) if 'policy_ok' in live_exec else live_ok
        eff_ok = bool(live_exec['config_effective_ok']) if 'config_effective_ok' in live_exec else live_ok
        orch_ok = bool(live_exec['orchestration_ok']) if 'orchestration_ok' in live_exec else live_ok
        live_errors = [str(e) for e in (live_exec.get('errors') or []) if e]
        post_errors = [str(e) for e in (live_exec.get('post_verify_errors') or []) if e]
        startup_mode = str(summary.get('startup_mode') or ot.get('startup_mode') or 'reuse')
        orch_total_ms = float(
            timings.get('orchestration_total_ms')
            or timings.get('orchestrate_and_apply_ms')
            or timings.get('live_apply_and_verify_ms')
            or 0.0
        )

        waves = summary.get('dag_waves') or []
        wave_items = [
            f"第 {idx + 1} 波次：" + '、'.join(NF_LABELS.get(n['function_id'], n['function_id']) for n in w)
            for idx, w in enumerate(waves)
        ]
        self._update_stage(
            job_id, 'dispatch', status='done',
            summary=f'完成 {len(waves)} 个 DAG 波次展开与控制指令下发',
            elapsed_ms=float(stages_ms.get('dispatch_ms') or timings.get('dispatch_ms') or 0.0),
            details=[{'group': 'DAG 下发波次', 'items': wave_items or ['已下发编排配置']}],
        )

        k8s_acts = summary.get('k8s_lifecycle') or []
        c_items = [
            f"{a.get('deployment')}：{_startup_label('cold_start' if a.get('action') != 'reused' else 'reuse')} @ {NODE_LABELS.get(a.get('target_node') or '', a.get('target_node') or '—')}（Pod IP {a.get('pod_ip') or '—'}）"
            for a in k8s_acts
        ]
        self._update_stage(
            job_id, 'container', status='done',
            summary=(
                f"第一次冷启动：{len(k8s_acts)} 类容器从 0 副本拉起至 Ready"
                if startup_mode == 'cold_start'
                else f"第二次/实例复用：目标功能容器均已 Ready 直接命中"
            ),
            elapsed_ms=float(stages_ms.get('image_or_reuse_ms') or timings.get('image_or_reuse_ms') or 0.0),
            details=[{'group': '容器拉起与复用明细', 'items': c_items or ['命中运行中功能实例']}],
        )

        qos_steps = live_exec.get('steps') or []
        action_labels = {'created': '新建策略', 'updated': '撤旧建新调整', 'reused': '幂等复用既有策略'}
        pol_items = [
            f"{str(st.get('slot', '')).upper()} 原生保障（{action_labels.get(st.get('policy_action', 'created'), '已配置')}）：min={st.get('min_mbps')} / max={st.get('max_mbps')} Mbps → 队列 {st.get('class_id') or '已分配'}（单步 {st.get('apply_elapsed_ms', 0):.1f} ms）"
            for st in qos_steps
        ]
        for sc in live_exec.get('steer_checks') or []:
            pol_items.append(f"引导网关就绪（{str(sc.get('slot') or '').upper()}）：{sc.get('gateway_instance')}，计划目标域 {sc.get('target_location')}，网关入口 {sc.get('data_endpoint')}")
        pol_details = [{'group': '带宽保障配置与网关检查明细', 'items': pol_items or ['已提交原生保障策略']}]
        if live_errors:
            pol_details.append({'group': '执行异常详情', 'items': live_errors})

        pol_ms = float(
            stages_ms.get('policy_adjust_ms')
            if 'policy_adjust_ms' in stages_ms
            else (timings.get('policy_adjust_ms') if 'policy_adjust_ms' in timings else (timings.get('live_apply_and_verify_ms') or 0.0))
        )
        eff_ms = float(stages_ms.get('config_effective_ms') or timings.get('config_effective_ms') or 0.0)

        self._update_stage(
            job_id, 'policy', status='done' if policy_ok else 'fail',
            summary=(
                'UE 下行带宽配置完成'
                if policy_ok else f"带宽保障配置异常：{(live_errors[0][:120] if live_errors else '原生保障下发未通过')}"
            ),
            elapsed_ms=pol_ms,
            details=pol_details,
        )

        eff_classes = live_exec.get('effective_classes') or live_exec.get('after_classes') or []
        committed_k = live_exec.get('committed_kbps')
        headroom_k = live_exec.get('headroom_kbps')
        eff_items = [f'编排计时终点 T_end 已锁定：合计 {_fmt_ms(orch_total_ms)}（{_startup_label(startup_mode)}）']
        if eff_classes:
            eff_items.append(f"OAI UPF 活跃队列：{', '.join(eff_classes)}")
        if committed_k is not None and headroom_k is not None:
            eff_items.append(f'共享下行预算：已预留 {committed_k / 1000.0:.2f} Mbps / 剩余 {headroom_k / 1000.0:.2f} Mbps')
        self._update_stage(
            job_id, 'effective', status='done' if eff_ok else 'fail',
            summary=(
                f'集群配置已核验生效（编排停表合计 {_fmt_ms(orch_total_ms)}）'
                if eff_ok else '配置生效核验未通过'
            ),
            elapsed_ms=eff_ms,
            details=[{'group': '集群生效核验（T_end 停表）', 'items': eff_items}],
            phase='idle',
        )

        # ---- 停表（T_end）之后的附加业务验证（严格不计入编排耗时） ----
        post_items: list[str] = []
        topo_metrics: dict[str, float] = {}
        for m in live_exec.get('measurements') or []:
            slot = str(m.get('slot', '')).upper()
            mbps = m.get('received_mbps') or (m.get('metrics') or {}).get('received_mbps')
            conc = '达标' if m.get('conclusion') == 'met' else str(m.get('conclusion', '待确认'))
            if mbps is not None:
                val = round(float(mbps), 2)
                post_items.append(f'{slot} 下行实测：{float(mbps):.3f} Mbps（{conc}，测速耗时不计入编排）')
                if slot == 'UE1':
                    topo_metrics['ue1Mbps'] = val
                elif slot == 'UE2':
                    topo_metrics['ue2Mbps'] = val
            elif m.get('error'):
                post_items.append(f"{slot} 后置测速异常：{str(m['error'])[:120]}（不计入编排耗时）")
        for pe in post_errors:
            if not any(pe[:40] in item for item in post_items):
                post_items.append(f'后置测速异常：{pe[:120]}（不计入编排耗时）')
        video_e2e = summary.get('video_e2e')
        if video_e2e is not None:
            if video_e2e.get('skipped'):
                post_items.append(f"边缘视频传输核验：已跳过（{video_e2e.get('reason', '前置步骤未通过')}）")
            else:
                v_ok = bool(video_e2e.get('passed'))
                post_items.append(f"边缘视频传输与 UE1 接收：{'通过' if v_ok else '未通过'}（业务传输耗时不计入编排）")

        excl_ms = (ot.get('excluded_post_verification_ms') or {})
        restored = bool(live_exec.get('baseline_restored', True))
        retained_now = bool(live_exec.get('retained', not auto_recover)) and orch_ok
        res_policies = live_exec.get('resident_policies') or []

        summary_lines = [
            f'编排合计耗时（T_start → T_end）：{_fmt_ms(orch_total_ms)} · {_startup_label(startup_mode)}',
        ]
        with self.lock:
            rep = self.jobs[job_id].get('replan') or {}
            if rep.get('triggered'):
                summary_lines.append(f"局部重规划（独立单列）：{_fmt_ms(rep.get('elapsedMs'))}（{rep.get('rounds')} 轮）")
        if not orch_ok:
            err_msg = live_errors[0][:140] if live_errors else '原生保障下发或核验未通过'
            summary_lines.append(f'原生保障阶段异常：{err_msg}')
        if post_items:
            summary_lines.extend(post_items)
        if auto_recover and not restored:
            summary_lines.append('撤场告警：UPF 队列基线未完全恢复，请查看导出报告。')

        with self.lock:
            if retained_now:
                comm_mbps = round(sum(float(p.get('committed_mbps') or 0.0) for p in res_policies), 2)
                if comm_mbps == 0.0 and committed_k is not None:
                    comm_mbps = round(float(committed_k) / 1000.0, 2)
                self.resident_state = {
                    'active': True,
                    'committedMbps': comm_mbps,
                    'limitMbps': 10.0,
                    'policies': res_policies,
                    'updatedAt': _utc_now(),
                }
            elif auto_recover and restored:
                self.resident_state = {
                    'active': False,
                    'committedMbps': 0.0,
                    'limitMbps': 10.0,
                    'policies': [],
                    'updatedAt': _utc_now(),
                }

            job = self.jobs[job_id]
            job['topoMetrics'] = topo_metrics
            job['startupMode'] = startup_mode
            job['startupLabel'] = _startup_label(startup_mode)
            job['status'] = 'completed' if summary.get('passed') else 'failed'
            job['passed'] = bool(summary.get('passed'))
            job['phase'] = 'idle'
            job['orchestrationLocked'] = True
            job['orchestrationMs'] = orch_total_ms
            job['orchestrationText'] = _fmt_ms(orch_total_ms)
            job['elapsedMs'] = orch_total_ms
            job['elapsedText'] = _fmt_ms(orch_total_ms)
            job['postVerification'] = {
                'enabled': bool(post_items),
                'status': 'done' if summary.get('passed') else ('fail' if post_items else 'idle'),
                'items': post_items,
                'iperfMs': float(excl_ms.get('iperf_ms') or 0.0),
                'videoMs': float(excl_ms.get('video_e2e_ms') or 0.0),
                'cleanupMs': float(excl_ms.get('cleanup_ms') or 0.0),
            }
            if auto_recover:
                job['retentionState'] = 'reset' if restored else 'reset_warn'
            else:
                job['retentionState'] = 'pending_choice' if retained_now else 'no_mutation'
            job['finishedAt'] = _utc_now()
            job['summaryLines'] = summary_lines
            job['callFlow'] = self._build_call_flow(
                mode='live', startup_mode=startup_mode, stages=job['stages'],
                replan=job['replan'], orchestration_ms=orch_total_ms, raw_summary=summary,
            )
            job['rawReport'] = summary

    def lifecycle_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        """请求完成后的双选项操作：保留运行态（retain） vs 有序撤场归零（reset），以及清空会话视图（clear_session）。"""
        if not isinstance(payload, dict):
            raise ValueError('请求体必须为 JSON 对象。')
        action = payload.get('action')
        job_id = payload.get('jobId')
        if action not in ('retain', 'reset', 'clear_session'):
            raise ValueError('action 须为 retain、reset 或 clear_session。')

        with self.lock:
            if self.active_job_id and self.jobs[self.active_job_id]['status'] == 'running':
                raise RuntimeError('当前有编排任务正在运行，请等待完成后再操作。')

            if action == 'clear_session':
                self.session_job_ids.clear()
                self.active_job_id = None
                return {'ok': True, 'action': 'clear_session', 'message': '已清空当前会话消息列表（集群运行态未变更）。', 'state': self.state()}

            if action == 'retain':
                target = self.jobs.get(job_id) if isinstance(job_id, str) else None
                if target is not None:
                    target['retentionState'] = 'retained'
                self.resident_state['active'] = True
                self.resident_state['updatedAt'] = _utc_now()
                return {
                    'ok': True,
                    'action': 'retain',
                    'message': '已保留当前运行态（测试流量已停止，功能容器与生效策略保持驻留，可继续测试实例复用或叠加新业务）。',
                    'job': self._job_public(target) if target else None,
                    'resident': dict(self.resident_state),
                }

        # action == 'reset'：执行有序撤场归零（逆序撤回 UPF 策略与绑定 + 将动态 K8s 容器缩容回 0 副本休眠态）
        if not self.enabled:
            raise RuntimeError('归档回放模式禁止执行集群撤场操作。')

        k8s_drv: K8sRuntimeDriver | None = None
        cfg_p = self.kubeconfig if self.kubeconfig.is_absolute() else (REPO_ROOT / self.kubeconfig)
        if cfg_p.is_file():
            k8s_drv = K8sRuntimeDriver(kubeconfig_path=cfg_p)

        reset_res = reset_live_environment(
            k8s_driver=k8s_drv, scale_down_containers=(k8s_drv is not None),
            on_signal=(lambda row: self._record_signal(job_id, row)) if isinstance(job_id, str) else None)
        with self.lock:
            for jid in self.session_job_ids:
                j = self.jobs.get(jid)
                if j and j.get('retentionState') in ('pending_choice', 'retained'):
                    j['retentionState'] = 'reset'
            if isinstance(job_id, str) and job_id in self.jobs:
                self.jobs[job_id]['retentionState'] = 'reset'
            self.resident_state = {
                'active': False,
                'committedMbps': 0.0,
                'limitMbps': 10.0,
                'policies': [],
                'updatedAt': _utc_now(),
            }
            target = self.jobs.get(job_id) if isinstance(job_id, str) else None

        k8s_st = self.k8s_status()
        scaled_cnt = len(reset_res.get('k8s_scaled_down') or [])
        wd_cnt = sum(1 for c in (reset_res.get('assure_reset', {}).get('cleanup') or []) if c.get('action') == 'withdraw')
        return {
            'ok': bool(reset_res.get('ok')),
            'action': 'reset',
            'elapsedMs': reset_res.get('elapsed_ms'),
            'message': f"有序撤场归零完成：已逆序撤回 {wd_cnt} 条 UPF 带宽策略，{scaled_cnt} 类动态容器已缩回 0 副本休眠基线（耗时 {_fmt_ms(reset_res.get('elapsed_ms'))}）。",
            'job': self._job_public(target) if target else None,
            'resident': dict(self.resident_state),
            'k8s': k8s_st,
            'detail': reset_res,
        }

    # ---- K8s 动态容器只读查询与受控启停/迁移 ----
    def _k8s_driver(self) -> K8sRuntimeDriver:
        cfg = self.kubeconfig if self.kubeconfig.is_absolute() else (REPO_ROOT / self.kubeconfig)
        return K8sRuntimeDriver(kubeconfig_path=cfg)

    def k8s_status(self) -> dict[str, Any]:
        if not self.enabled:
            return {
                'available': False, 'reason': '回放模式不可连接集群',
                'videoActive': None, 'videoNode': None,
                'cpuReservedM': None, 'cpuSavedPct': None, 'functions': {},
            }
        try:
            driver = self._k8s_driver()
            statuses = driver.list_function_status()
            vid = statuses.get('video_process')
            # 未就绪副本仍有资源请求，不能把未就绪当作已经释放预留。
            cpu_m = sum(st.cpu_request_m * st.replicas_desired for st in statuses.values())
            saved_pct = round((450 - cpu_m) / 450 * 100.0, 1)
            fn_map = {}
            for k, st in statuses.items():
                fn_map[k] = {
                    'ready': st.ready and st.replicas_ready > 0,
                    'readyReplicas': st.replicas_ready,
                    'desiredReplicas': st.replicas_desired,
                    'nodeName': st.node_name,
                    'podName': st.pod_name,
                    'phase': st.phase,
                    'cpuRequestM': st.cpu_request_m,
                    'memRequestMi': st.mem_request_mi,
                }
            return {
                'available': True,
                'videoActive': bool(vid and vid.replicas_desired > 0),
                'videoNode': vid.node_name if vid else None,
                'cpuReservedM': cpu_m,
                'cpuSavedPct': saved_pct,
                'functions': fn_map,
            }
        except Exception as exc:
            return {
                'available': False,
                'reason': str(exc)[:200],
                'videoActive': None,
                'videoNode': None,
                'cpuReservedM': None,
                'cpuSavedPct': None,
                'functions': {},
            }

    def k8s_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.enabled:
            raise RuntimeError('归档回放模式禁止操作集群容器。')
        if not isinstance(payload, dict):
            raise ValueError('请求体必须为 JSON 对象。')
        action = payload.get('action')
        if action not in ('toggle_video', 'migrate_video'):
            raise ValueError('仅支持 toggle_video 或 migrate_video 操作。')
        with self.lock:
            if self.active_job_id and self.jobs[self.active_job_id]['status'] == 'running':
                raise RuntimeError('当前有编排任务运行中，请稍后再操作容器。')
        driver = self._k8s_driver()
        before = driver.list_function_status()['video_process']
        endpoints = runtime_configuration().section('functions')
        edge_node = endpoints['edge-video-processing']['node']
        core_node = endpoints['native-assurance']['node']
        if action == 'toggle_video':
            if before.replicas_desired > 0:
                res = driver.scale_function('video_process', 0)
                msg = f'边缘视频处理已休眠（释放资源，耗时 {res.elapsed_s:.2f} s）'
            else:
                target_node = before.node_name or edge_node
                res = driver.ensure_function_on_node('video_process', target_node)
                msg = f'边缘视频处理已在 {NODE_LABELS.get(target_node, target_node)} 唤醒（耗时 {res.elapsed_s:.2f} s）'
        else:
            current_node = before.node_name or edge_node
            target_node = core_node if current_node == edge_node else edge_node
            res = driver.ensure_function_on_node('video_process', target_node)
            msg = f'边缘视频处理已迁移至 {NODE_LABELS.get(target_node, target_node)}（耗时 {res.elapsed_s:.2f} s）'
        status = self.k8s_status()
        return {'ok': True, 'message': msg, 'elapsedMs': round(res.elapsed_s * 1000), 'k8s': status}
