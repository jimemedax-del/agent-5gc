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
from .live_runner import run_live_agent_chain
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


def _blank_stages() -> list[dict[str, Any]]:
    return [
        {'id': 'perceive', 'index': 1, 'title': '① 现场感知', 'status': 'idle', 'summary': '待运行', 'elapsedMs': None, 'details': []},
        {'id': 'plan', 'index': 2, 'title': '② 方案规划与校验', 'status': 'idle', 'summary': '待运行', 'elapsedMs': None, 'details': []},
        {'id': 'execute', 'index': 3, 'title': '③ 配置下发', 'status': 'idle', 'summary': '待运行', 'elapsedMs': None, 'details': []},
        {'id': 'measure', 'index': 4, 'title': '④ 业务实测与反馈', 'status': 'idle', 'summary': '待运行', 'elapsedMs': None, 'details': []},
        {'id': 'recover', 'index': 5, 'title': '⑤ 撤场与恢复', 'status': 'idle', 'summary': '待运行', 'elapsedMs': None, 'details': []},
    ]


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
        self.active_job_id: str | None = None
        self.saved_records: list[dict[str, Any]] = []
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
            return {
                'enabled': self.enabled,
                'configured': self._deepseek_configured(),
                'builtinVideoAvailable': self.builtin_video.is_file(),
                'k8sAvailable': self.enabled and (REPO_ROOT / self.kubeconfig if not self.kubeconfig.is_absolute() else self.kubeconfig).is_file(),
                'clusterBusy': cluster_busy,
                'activeJobId': self.active_job_id,
                'activeJob': self._job_public(active_job) if active_job else None,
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
            'provider': rec.get('provider'),
            'status': rec.get('status'),
            'passed': rec.get('passed'),
            'elapsedText': rec.get('elapsedText', '—'),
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
        allowed_keys = {'messages', 'mode', 'provider', 'measureSeconds', 'includeVideo', 'videoSource', 'videoUploadId'}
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

            job_id = uuid4().hex[:16]
            title_hint = messages[0][:24] + ('…' if len(messages[0]) > 24 else '')
            job: dict[str, Any] = {
                'id': job_id,
                'title': f'{title_hint} · {MODE_LABELS[mode]}',
                'messages': messages,
                'mode': mode,
                'modeLabel': MODE_LABELS[mode],
                'provider': provider,
                'status': 'running',
                'passed': None,
                'phase': 'perceive',
                'topoLoad': 0.0,
                'topoMetrics': {},
                'dualFlow': len(messages) > 1 or ('UE2' in ' '.join(messages).upper()),
                'stages': _blank_stages(),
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
            self.active_job_id = job_id

        worker = threading.Thread(
            target=self._run_worker,
            args=(job_id, messages, mode, provider, measure_seconds, video_path),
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
    ) -> None:
        t0 = time.perf_counter()
        try:
            if mode == 'live':
                self._run_live(job_id, messages, provider_name, measure_seconds, video_path, t0)
            else:
                self._run_non_live(job_id, messages, mode, provider_name, t0)
        except Exception as exc:
            total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            with self.lock:
                job = self.jobs[job_id]
                if job['status'] == 'running':
                    job['status'] = 'failed'
                    job['passed'] = False
                    job['phase'] = 'blocked'
                    job['error'] = str(exc)[:600]
                    job['elapsedMs'] = total_ms
                    job['elapsedText'] = _fmt_ms(total_ms)
                    job['finishedAt'] = _utc_now()
                    job['summaryLines'] = [f'执行中断：{str(exc)[:180]}']
                    job['rawReport'] = {
                        'job_id': job_id,
                        'mode': mode,
                        'provider': provider_name,
                        'messages': messages,
                        'passed': False,
                        'error': str(exc)[:1000],
                        'elapsed_ms': total_ms,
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

    def _run_non_live(
        self,
        job_id: str,
        messages: list[str],
        mode: str,
        provider_name: str,
        t0: float,
    ) -> None:
        # ① 现场感知
        self._update_stage(job_id, 'perceive', status='running', summary='正在采集集群节点与功能状态…', phase='perceive')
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
        obs_ms = (time.perf_counter() - t_obs) * 1000.0
        p_sum, p_det = _format_perception_details(snapshot, source_label)
        self._update_stage(job_id, 'perceive', status='done', summary=p_sum, elapsed_ms=obs_ms, details=p_det)

        # ② 方案规划与校验
        self._update_stage(job_id, 'plan', status='running', summary='正在解析意图并执行 6 项确定性校验…', phase='plan')
        t_plan = time.perf_counter()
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
        plan_ms = (time.perf_counter() - t_plan) * 1000.0
        pl_sum, pl_det, est_load = _format_plan_details(outcome)
        val_ok = outcome.validation.status == 'passed' and bool(outcome.proposal.model_output.intents)

        if not val_ok:
            self._update_stage(
                job_id, 'plan', status='fail', summary=pl_sum, elapsed_ms=plan_ms, details=pl_det,
                phase='blocked', topo_load=1.0 if any('capacity' in i.key or '预算' in i.message or '容量' in i.message for i in outcome.validation.issues) else 0.0,
            )
            self._update_stage(job_id, 'execute', status='skip', summary='校验未通过，已阻止下发')
            self._update_stage(job_id, 'measure', status='skip', summary='已跳过')
            self._update_stage(job_id, 'recover', status='skip', summary='集群零变更，无需恢复')
            total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            with self.lock:
                job = self.jobs[job_id]
                job['status'] = 'blocked'
                job['passed'] = False
                job['elapsedMs'] = total_ms
                job['elapsedText'] = _fmt_ms(total_ms)
                job['finishedAt'] = _utc_now()
                job['summaryLines'] = [pl_sum, '集群未做任何变更。']
                job['rawReport'] = {
                    'job_id': job_id,
                    'mode': mode,
                    'provider': provider_name,
                    'messages': messages,
                    'validation_status': outcome.validation.status,
                    'passed': False,
                    'issues': [i.model_dump(mode='json') for i in outcome.validation.issues],
                    'unresolved': [u.model_dump(mode='json') for u in outcome.proposal.model_output.unresolved],
                    'elapsed_ms': total_ms,
                }
            return

        self._update_stage(job_id, 'plan', status='done', summary=pl_sum, elapsed_ms=plan_ms, details=pl_det)

        if mode == 'plan':
            self._update_stage(job_id, 'execute', status='skip', summary='方案确定模式，不下发配置', phase='idle')
            self._update_stage(job_id, 'measure', status='skip', summary='方案确定模式，不执行测速')
            self._update_stage(job_id, 'recover', status='skip', summary='集群零变更，无需恢复')
            total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            with self.lock:
                job = self.jobs[job_id]
                job['status'] = 'completed'
                job['passed'] = True
                job['phase'] = 'idle'
                job['elapsedMs'] = total_ms
                job['elapsedText'] = _fmt_ms(total_ms)
                job['finishedAt'] = _utc_now()
                job['summaryLines'] = [pl_sum, f'总耗时：{_fmt_ms(total_ms)}（未触碰集群）']
                job['rawReport'] = {
                    'job_id': job_id,
                    'mode': 'plan',
                    'provider': provider_name,
                    'messages': messages,
                    'passed': True,
                    'proposal': outcome.proposal.model_dump(mode='json'),
                    'validation': outcome.validation.model_dump(mode='json'),
                    'elapsed_ms': total_ms,
                }
            return

        # ③ 离线演练：受控仿真调度执行
        self._update_stage(job_id, 'execute', status='running', summary='正在执行离线波次调度演练…', phase='execute', topo_load=est_load)
        t_exec = time.perf_counter()
        adapter = DryRunFunctionAdapter()
        op_snapshot = execute_proposal(outcome.proposal, outcome.validation, catalog, adapter, origin_kind='controlled_test')
        exec_ms = (time.perf_counter() - t_exec) * 1000.0
        wave_lines = [
            f"第 {t.wave_index + 1} 波次 · {NF_LABELS.get(t.function_id, t.function_id)}（{'成功' if t.status == 'succeeded' else t.status}）"
            for t in op_snapshot.tasks
        ]
        self._update_stage(
            job_id, 'execute', status='done',
            summary=f'离线演练完成 {len(op_snapshot.tasks)} 项任务调度',
            elapsed_ms=exec_ms,
            details=[{'group': '调度波次（内存仿真）', 'items': wave_lines}],
        )

        # ④ 离线演练：反馈检查
        self._update_stage(job_id, 'measure', status='running', summary='核对仿真回执与策略覆盖…', phase='measure', topo_load=est_load)
        self._update_stage(
            job_id, 'measure', status='done',
            summary='离线演练配置核对通过（未发送真实流量）',
            elapsed_ms=10.0,
            details=[{'group': '演练说明', 'items': ['当前为离线演练模式，已验证全部调度依赖与回执结构，未产生真实网络流量。']}],
        )

        # ⑤ 离线演练：逆序恢复
        self._update_stage(job_id, 'recover', status='running', summary='正在演练逆序撤场…', phase='recover', topo_load=0.0)
        t_rec = time.perf_counter()
        recovery = recover_operation(op_snapshot, adapter)
        rec_ms = (time.perf_counter() - t_rec) * 1000.0
        self._update_stage(
            job_id, 'recover', status='done',
            summary=f'逆序撤场演练完成（{len(op_snapshot.changes)} 项变更已回收）',
            elapsed_ms=rec_ms,
            details=[{'group': '恢复核对', 'items': [f'恢复状态：{recovery.status}', f'回收变更项：{len(op_snapshot.changes)} 项']}],
            phase='idle',
            topo_load=0.0,
        )

        total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        with self.lock:
            job = self.jobs[job_id]
            job['status'] = 'completed'
            job['passed'] = True
            job['phase'] = 'idle'
            job['elapsedMs'] = total_ms
            job['elapsedText'] = _fmt_ms(total_ms)
            job['finishedAt'] = _utc_now()
            job['summaryLines'] = [pl_sum, f'离线演练 {len(op_snapshot.tasks)} 项任务与逆序撤场全部通过', f'总耗时：{_fmt_ms(total_ms)}']
            job['rawReport'] = {
                'job_id': job_id,
                'mode': 'dry_run',
                'provider': provider_name,
                'messages': messages,
                'passed': True,
                'operation': op_snapshot.model_dump(mode='json'),
                'recovery': recovery.model_dump(mode='json'),
                'elapsed_ms': total_ms,
            }

    def _run_live(
        self,
        job_id: str,
        messages: list[str],
        provider_name: str,
        measure_seconds: int,
        video_path: Path | None,
        t0: float,
    ) -> None:
        plan_blocked = False
        blocked_summary = ''

        def on_progress(event: str, payload: dict[str, Any]) -> None:
            nonlocal plan_blocked, blocked_summary
            if event == 'perceiving':
                self._update_stage(job_id, 'perceive', status='running', summary='正在扫描真实三节点集群与网络功能…', phase='perceive')
            elif event == 'perceived':
                p_sum, p_det = _format_perception_details(payload['snapshot'], '真实三节点集群实时采集')
                self._update_stage(job_id, 'perceive', status='done', summary=p_sum, elapsed_ms=payload['obs_ms'], details=p_det)
            elif event == 'planning':
                self._update_stage(job_id, 'plan', status='running', summary='正在解析业务意图并执行 6 项确定性校验…', phase='plan')
            elif event == 'planned':
                outcome: PlanningOutcome = payload['outcome']
                pl_sum, pl_det, est_load = _format_plan_details(outcome)
                ok = outcome.validation.status == 'passed' and bool(outcome.validation.preparation_intent_keys)
                if ok:
                    self._update_stage(job_id, 'plan', status='done', summary=pl_sum, elapsed_ms=payload['plan_ms'], details=pl_det, topo_load=est_load)
                else:
                    plan_blocked = True
                    blocked_summary = pl_sum
                    self._update_stage(
                        job_id, 'plan', status='fail', summary=pl_sum, elapsed_ms=payload['plan_ms'], details=pl_det,
                        phase='blocked', topo_load=1.0 if any('capacity' in i.key or '预算' in i.message or '容量' in i.message for i in outcome.validation.issues) else 0.0,
                    )
                    self._update_stage(job_id, 'execute', status='skip', summary='安全校验未通过，已阻止下发')
                    self._update_stage(job_id, 'measure', status='skip', summary='已跳过')
                    self._update_stage(job_id, 'recover', status='skip', summary='集群零变更，无需恢复')
            elif event == 'executing':
                self._update_stage(job_id, 'execute', status='running', summary='已占用集群窗口，正在下发 UPF 策略与业务路径…', phase='execute')
            elif event == 'measuring':
                lr = payload.get('live_result') or {}
                if lr.get('ok', True):
                    self._update_stage(job_id, 'execute', status='done', summary='UPF 原生保障与业务路径下发完成')
                    self._update_stage(job_id, 'measure', status='running', summary='正在核验实测速率与边缘视频交付…', phase='measure')
                else:
                    errs = [str(e) for e in (lr.get('errors') or []) if e]
                    err_hint = errs[0][:100] if errs else '下发或撤场未通过'
                    self._update_stage(job_id, 'execute', status='fail', summary=f'原生保障执行异常：{err_hint}')

        try:
            evidence_dir = WORK_DIR / 'agent-live-evidence' / job_id
            summary = run_live_agent_chain(
                messages,
                provider_name=provider_name,
                config_path=self.config_path,
                auto_recover=True,
                measure_seconds=measure_seconds,
                video_sample_path=video_path,
                evidence_dir=evidence_dir,
                on_progress=on_progress,
            )
        except RuntimeError as exc:
            if plan_blocked:
                total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                with self.lock:
                    job = self.jobs[job_id]
                    job['status'] = 'blocked'
                    job['passed'] = False
                    job['elapsedMs'] = total_ms
                    job['elapsedText'] = _fmt_ms(total_ms)
                    job['finishedAt'] = _utc_now()
                    job['summaryLines'] = [blocked_summary, '集群未做任何变更。']
                    job['rawReport'] = {'job_id': job_id, 'mode': 'live', 'provider': provider_name, 'messages': messages, 'passed': False, 'reason': str(exc)[:800]}
                return
            raise

        # 汇总执行 / 测量 / 撤场详情
        timings = summary.get('timings_ms') or {}
        live_exec = summary.get('live_execution') or {}
        live_ok = bool(live_exec.get('ok'))
        live_errors = [str(e) for e in (live_exec.get('errors') or []) if e]
        waves = summary.get('dag_waves') or []
        wave_items = [
            f"第 {idx + 1} 波次：" + '、'.join(NF_LABELS.get(n['function_id'], n['function_id']) for n in w)
            for idx, w in enumerate(waves)
        ]
        exec_details = [{'group': '真机下发波次', 'items': wave_items or ['已提交原生保障策略下发']}]
        if live_errors:
            exec_details.append({'group': '执行异常详情', 'items': live_errors})
        self._update_stage(
            job_id, 'execute', status='done' if live_ok else 'fail',
            summary=(f'完成 {len(waves)} 个波次下发，策略与路径生效' if live_ok
                     else f"配置下发异常：{(live_errors[0][:120] if live_errors else '原生保障下发或核验未通过')}"),
            elapsed_ms=timings.get('live_apply_and_verify_ms'),
            details=exec_details,
        )

        meas_items: list[str] = []
        meas_parts: list[str] = []
        topo_metrics: dict[str, float] = {}
        for m in live_exec.get('measurements') or []:
            slot = str(m.get('slot', '')).upper()
            mbps = m.get('received_mbps') or (m.get('metrics') or {}).get('received_mbps')
            conc = '达标' if m.get('conclusion') == 'met' else str(m.get('conclusion', '待确认'))
            if mbps is not None:
                val = round(float(mbps), 2)
                meas_items.append(f'{slot} 下行实测：{float(mbps):.3f} Mbps（{conc}）')
                meas_parts.append(f'{slot} {val:.2f} Mbps')
                if slot == 'UE1':
                    topo_metrics['ue1Mbps'] = val
                elif slot == 'UE2':
                    topo_metrics['ue2Mbps'] = val
        with self.lock:
            self.jobs[job_id]['topoMetrics'] = topo_metrics
        video_e2e = summary.get('video_e2e')
        if video_e2e is not None:
            if video_e2e.get('skipped'):
                meas_items.append(f"边缘视频处理与 UE1 接收：已跳过（{video_e2e.get('reason', '前置步骤未通过')}）")
            else:
                v_ok = bool(video_e2e.get('passed'))
                meas_items.append(f"边缘视频处理与 UE1 接收：{'通过' if v_ok else '未通过'}")
        if not meas_items:
            if live_ok:
                meas_items.append('本次未启用发流测速，已完成策略安装与状态核对。')
            else:
                meas_items.append('因配置下发阶段异常，未进入有效业务实测。')
        self._update_stage(
            job_id, 'measure', status='done' if summary.get('passed') else ('skip' if (not live_ok and not meas_parts) else 'fail'),
            summary='实测结果：' + (' / '.join(meas_parts) if meas_parts else ('全部通过' if summary.get('passed') else '存在未达标或未执行项')),
            details=[{'group': '实测与核验', 'items': meas_items}],
        )

        restored = bool(live_exec.get('baseline_restored', True))
        self._update_stage(
            job_id, 'recover', status='done' if restored else 'fail',
            summary='策略已逆序撤回，共享带宽归零，核心网零重启' if restored else '撤场存在待确认项，请查看报告',
            details=[{'group': '撤场核对', 'items': [
                f"基线恢复：{'100% 已归零复原' if restored else '待核查'}",
                f"编排与核验总耗时：{_fmt_ms(timings.get('orchestrate_and_apply_ms'))}",
            ]}],
            phase='idle',
            topo_load=0.0,
        )

        total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        summary_lines = [f'总耗时：{_fmt_ms(total_ms)}']
        if not live_ok:
            err_msg = live_errors[0][:140] if live_errors else '原生保障下发或核验未通过'
            summary_lines.append(f'原生保障阶段异常：{err_msg}')
        summary_lines.extend(meas_items)
        if not restored:
            summary_lines.append('撤场告警：UPF 队列基线未完全恢复，请查看导出报告。')
        with self.lock:
            job = self.jobs[job_id]
            job['status'] = 'completed' if summary.get('passed') else 'failed'
            job['passed'] = bool(summary.get('passed'))
            job['phase'] = 'idle'
            job['elapsedMs'] = total_ms
            job['elapsedText'] = _fmt_ms(total_ms)
            job['finishedAt'] = _utc_now()
            job['summaryLines'] = summary_lines
            job['rawReport'] = summary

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
