"""R3 model-generated function chains and deterministic draft validation.

This extension reuses the Agent provider, memory, budgets and event journal.
Execution is deliberately separate from proposal validity and capability evidence.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.request import build_opener, ProxyHandler
from uuid import uuid4

from .functional_contracts import (FunctionCatalog, FunctionalObservation, FunctionalProposal,
    FunctionalReply, FunctionalSession, FunctionalValidation, FunctionalDeploymentPreview,
    FunctionInstancePreview, ServicePreview)
from .live_requirements import belongs_to_user, bound_matches, user_clauses, UE_MENTION
from .readonly import NoRedirect, numeric_sources_valid
from .schemas import Budget, Phase, fingerprint
from .workflow import Workflow

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / 'infra/cnfs/function-catalog.json'


def messages_ref(messages):
    return hashlib.sha256(json.dumps([m.model_dump(mode='json') for m in messages],
                                    sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def upper_metric_matches(quote, value, loss=False):
    """Bound common explicit upper-limit expressions, not arbitrary prose."""
    number = r'(\d+(?:\.\d+)?)'
    units = r'([%％])' if loss else r'(ms|毫秒|s|秒)'
    role = r'(?:丢包(?:率)?|loss)' if loss else r'(?:时延|延迟|latency)'
    upper = r'(?:不超过|最多|至多|上限|最高|低于|小于|<=|≤|at most|no more than)'
    expressions = [role + r'[^；。\d]{0,12}' + upper + r'\s*' + number + r'\s*' + units,
                   upper + r'[^；。\d]{0,8}' + role + r'\s*' + number + r'\s*' + units,
                   role + r'[^；。\d]{0,8}' + number + r'\s*' + units + r'\s*(?:以内|以下|上限)']
    for expression in expressions:
        for amount, unit in re.findall(expression, quote, re.I):
            scale = 1000 if unit in ('s', '秒') and not loss else 1
            if abs(float(amount) * scale - value) < 1e-8:
                return True
    return False


class FunctionalReader:
    def inspect_network(self):
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with opener.open('http://127.0.0.1:8765/api/state', timeout=8) as response:
            state = json.load(response)
        if state.get('error') or state.get('source') not in ('ssh', 'local') or not state.get('data'):
            raise ValueError('Real cluster observation is unavailable')
        data = state['data']
        at = datetime.fromisoformat(data['observedAt'])
        ready = (len(data['nodes']) == 3 and all(n['ready'] and not n['pressure'] for n in data['nodes'])
                 and bool(data['pods']) and all(p['ready'] for p in data['pods']))
        identities = sorted((n['name'], n['uid']) for n in data['nodes'])
        return FunctionalObservation(ref=hashlib.sha256(json.dumps([data['observedAt'], identities]).encode()).hexdigest(),
            observed_at=at, expires_at=at + timedelta(seconds=120), mode='observed',
            node_names=tuple(n['name'] for n in data['nodes']), ready=ready)


class FunctionalFixtureReader:
    """Read only an explicitly labelled fixture; never redate it as live data."""
    def __init__(self, path):
        self.value = FunctionalObservation.model_validate_json(Path(path).read_text(encoding='utf-8-sig'))
        if self.value.mode != 'fixture':
            raise ValueError('Offline observation must be explicitly marked fixture')

    def inspect_network(self):
        return self.value


def validate_proposal(proposal, messages, catalog, observation, now=None):
    """Validate content and bindings; never silently repair the model's selection."""
    now = now or datetime.now(timezone.utc)
    rejected, clarification, pending = [], [], list(catalog.unresolved)
    if proposal.messages_ref != messages_ref(messages) or proposal.catalog_ref != fingerprint(catalog) or proposal.observation_ref != observation.ref:
        rejected.append('方案与原始需求、功能目录或观测版本不一致')
    if not observation.observed_at <= now < observation.expires_at or not observation.ready:
        rejected.append('观测已过期、时间无效或集群未就绪')
    if set(observation.node_names) != {'lhm-virtual-machine', 'worker-upf', 'ran-test'}:
        rejected.append('节点身份不符合三节点试验床')
    texts = {m.id: m.text for m in messages}
    if len(texts) != len(messages):
        rejected.append('用户消息编号重复')
    mentioned = {'ue' + m[1] for text in texts.values() for m in UE_MENTION.finditer(text)}
    represented = {r.user_slot for r in proposal.requests if r.user_slot}
    if mentioned - represented:
        clarification.append('原话涉及的用户尚未全部表达：' + ', '.join(sorted(mentioned - represented)))
    all_sources = [s for r in proposal.requests for s in r.sources.values()] + list(proposal.unsupported_goals)
    if any(s.message_id not in texts or s.quote not in texts[s.message_id] for s in all_sources):
        rejected.append('引用不是用户逐字原话')
    else:
        for request in proposal.requests:
            if request.user_slot is None or request.business is None:
                clarification.append(request.service_id + '：需明确用户对象和业务类型')
                continue
            if not all(belongs_to_user(s, request.user_slot, texts) for s in request.sources.values()):
                rejected.append(request.service_id + '：目标引用不属于对应用户')
            if not re.search(r'(?<![a-z0-9])ue\s*' + request.user_slot[-1] + r'(?!\d)', request.sources['user_slot'].quote, re.I):
                rejected.append('用户对象引用不符')
            pattern = r'视频|video' if request.business == 'video' else r'大传输|大文件|批量传输|large.transfer|bulk.transfer'
            if not re.search(pattern, request.sources['business'].quote, re.I):
                rejected.append('业务类型缺少原话依据')
            if re.search(r'(?:不(?:运行|需要|是|做|进行|提供|部署)?|非)\s*(?:视频|video|大传输|大文件|批量传输)',
                         request.sources['business'].quote, re.I):
                clarification.append(request.service_id + '：业务引用包含否定，需明确正向业务类型')
            if request.destination is not None:
                target_pattern = r'边缘|edge' if request.destination == 'edge' else r'中心|核心侧|core'
                if not re.search(target_pattern, request.sources['destination'].quote, re.I):
                    rejected.append(request.service_id + '：目的位置与原话不一致')
            if request.business == 'video' and request.destination == 'core':
                clarification.append(request.service_id + '：中心位置要求与首版视频引导到边缘存在冲突')
            if not numeric_sources_valid(request):
                rejected.append('指标数值与原话单位不一致')
            clauses = [clause for owner, clause in user_clauses('；'.join(texts.values()))
                       if owner == request.user_slot]
            for key, pattern in {
                'min_bandwidth_mbps': r'(?:至少|最低|保底|下界|minimum|at least)[^；。]{0,16}\d+(?:\.\d+)?\s*(?:Mbps|Gbps|Kbps|Mb/s|MB/s|兆比特/秒)',
                'max_bandwidth_mbps': r'(?:上限|最高|限速|不超过|maximum|at most)[^；。]{0,12}\d+(?:\.\d+)?\s*(?:Mbps|Gbps|Kbps|Mb/s|MB/s|兆比特/秒)',
                'max_latency_ms': r'(?:时延|延迟|latency)[^；。]{0,14}\d+(?:\.\d+)?\s*(?:ms|毫秒|s|秒)',
                'max_loss_percent': r'(?:丢包|loss)[^；。]{0,14}\d+(?:\.\d+)?\s*[%％]',
            }.items():
                if getattr(request, key) is None and any(re.search(pattern, clause, re.I) for clause in clauses):
                    clarification.append(request.service_id + '：原话中的明确指标尚未完整提取：' + key)
            if request.destination is None and any(re.search(r'(?:引导|送|路由|转发|导向|放置|steer|route)[^；。]{0,12}(?:边缘|中心|核心侧|edge|core)', clause, re.I) for clause in clauses):
                clarification.append(request.service_id + '：原话中的目的位置尚未完整提取')
            for key in ('min_bandwidth_mbps', 'max_bandwidth_mbps'):
                value = getattr(request, key)
                if value is not None and not bound_matches(request.sources[key].quote, value, key.startswith('min_')):
                    rejected.append('带宽上下界角色与原话不一致')
            for key in ('max_latency_ms', 'max_loss_percent'):
                value = getattr(request, key)
                if value is not None and not upper_metric_matches(request.sources[key].quote, value, key == 'max_loss_percent'):
                    clarification.append(request.service_id + '：时延或丢包必须明确为对应上界：' + key)
    if proposal.unsupported_goals:
        clarification.append('存在尚未表达的目标，不能丢弃后继续执行')
    clarification.extend(proposal.ambiguities)
    requests = {r.service_id: r for r in proposal.requests}
    chains = {c.service_id: c for c in proposal.chains}
    if len(requests) != len(proposal.requests) or len(chains) != len(proposal.chains):
        rejected.append('业务标识重复')
    if len({r.user_slot for r in proposal.requests if r.user_slot}) != sum(r.user_slot is not None for r in proposal.requests):
        clarification.append('同用户多业务的复用与占用规则尚待对齐')
    if set(chains) - set(requests):
        rejected.append('方案包含需求中不存在的业务')
    entries = {entry.id: entry for entry in catalog.functions}
    for service, request in requests.items():
        if request.business is None or request.user_slot is None:
            continue
        if service not in chains:
            rejected.append(service + '：缺少功能链')
            continue
        chain = chains[service]
        if any(f.function_id not in entries for f in chain.functions):
            rejected.append(service + '：功能不在四类目录内')
            continue
        kinds = [entries[f.function_id].kind for f in chain.functions]
        expected = ['identify', 'steer', 'video_process', 'assure'] if request.business == 'video' else ['identify', 'steer', 'assure']
        if kinds != expected:
            rejected.append(service + '：功能选择或顺序不符合交接说明')
        for selected in chain.functions:
            entry = entries[selected.function_id]
            preceding = {entries[f.function_id].kind for f in chain.functions[:chain.functions.index(selected)]}
            if not set(entry.requires) <= preceding:
                rejected.append(service + '：未满足功能依赖：' + entry.id)
            if selected.node not in observation.node_names or selected.node not in entry.allowed_nodes:
                rejected.append(service + '：放置不在本目录草案与当前节点范围')
            if entry.kind == 'steer':
                if selected.destination is None:
                    clarification.append(service + '：需明确业务引导的目标位置')
                elif (request.business == 'video' and selected.destination != 'edge') or (request.destination is not None and selected.destination != request.destination):
                    rejected.append(service + '：业务引导目标与需求或视频边缘链不符')
            elif selected.destination is not None:
                rejected.append(service + '：目的位置只能配置在业务引导功能上')
            if entry.kind == 'assure' and selected.activation != 'deferred':
                rejected.append('当前方案未绑定已验收的原生保障能力，只能预留接口')
            elif entry.kind != 'assure' and selected.activation != 'planned':
                rejected.append(service + '：不能跳过识别、引导或视频处理')
            if not entry.verified:
                pending.append(entry.id + '：需独立能力与执行适配验收')
            if entry.preferred_node and entry.preferred_node != selected.node:
                pending.append(service + '：偏离优先放置，需说明与评审')
    if observation.mode == 'fixture':
        pending.append('夹具观测，仅用于离线开发验证')
    return FunctionalValidation(status='rejected' if rejected else 'clarify' if clarification else 'valid_draft',
        issues=tuple(rejected + clarification), pending=tuple(dict.fromkeys(pending)))


def preview_proposal(proposal, messages, catalog, observation, now=None):
    """Build a reviewable logical instance plan only after validating these exact inputs.

    No images, resource budgets, creation/reuse decisions or Kubernetes manifests
    are invented while the function implementations and admission rules are pending.
    """
    validation = validate_proposal(proposal, messages, catalog, observation, now)
    if validation.status != 'valid_draft':
        return validation, None
    entries = {f.id: f for f in catalog.functions}
    chains = {c.service_id: c for c in proposal.chains}
    services = []
    for request in proposal.requests:
        instances = []
        for selected in chains[request.service_id].functions:
            entry = entries[selected.function_id]
            instances.append(FunctionInstancePreview(
                instance_id=request.service_id + ':' + entry.id, function_id=entry.id, kind=entry.kind,
                node=selected.node, activation=selected.activation, destination=selected.destination,
                depends_on=tuple(i.instance_id for i in instances if i.kind in entry.requires),
                inputs=entry.inputs, outputs=entry.outputs, unresolved_configuration=entry.configuration))
        services.append(ServicePreview(request=request, instances=tuple(instances)))
    return validation, FunctionalDeploymentPreview(proposal_ref=fingerprint(proposal),
        catalog_ref=fingerprint(catalog), observation_ref=observation.ref, observation_mode=observation.mode,
        services=tuple(services), blockers=(*validation.pending,
            '功能实现、镜像与执行适配尚未验收；本预览不生成可下发 YAML',
            '实例创建/复用、占用及容量规则尚未冻结'))


class FunctionalWorkflow(Workflow):
    def __init__(self, memory, provider, tools=None, catalog=None, **kwargs):
        super().__init__(memory, provider, tools or FunctionalReader(), **kwargs)
        self.catalog = catalog or FunctionCatalog.model_validate_json(CATALOG.read_text(encoding='utf-8'))

    def create(self, budget=None):
        budget = budget or Budget(model_calls=2, queries=2, experiments=0, steps=8, tokens=65536, elapsed_seconds=240)
        if budget.experiments != 0:
            raise ValueError('Draft development does not authorize deployment')
        return self.memory.create(FunctionalSession(id=uuid4().hex, budget=budget))

    def _run(self, session):
        if session.mode != 'real_model_functional_preview' or session.budget.experiments != 0:
            self._stop(session, Phase.FAILED, '功能方案会话权限不符')
        session = self._save(session, 'functional_preview_reset', deployment_preview=None)
        session, observation = self._call(session, Phase.INSPECTING, 'functional_inspect', 'queries',
            lambda: FunctionalObservation.model_validate(self.tools.inspect_network()))
        session = self._save(session, 'functional_observation', observation=observation)
        if not observation.ready or not observation.observed_at <= self.now() < observation.expires_at:
            self._stop(session, Phase.REJECTED, '当前观测未就绪或过期')
        session, reply = self._call(session, Phase.PLANNING, 'functional_propose', 'model_calls',
            lambda: FunctionalReply.model_validate(self.provider.propose_functions(session.messages, self.catalog,
                observation, session.budget.tokens - session.usage.tokens)))
        result, preview = preview_proposal(reply.proposal, session.messages, self.catalog, observation, self.now())
        session = self._save(session, 'functional_validated', requirement=reply.proposal, plan=result,
                             deployment_preview=preview)
        return self._save(session, 'functional_preview_complete',
            phase=Phase.READ_ONLY_COMPLETE if result.status == 'valid_draft' else Phase.WAITING if result.status == 'clarify' else Phase.REJECTED,
            notes=('功能方案草案已校验；未下发 YAML、未修改集群、未承诺原生保障', *result.issues, *result.pending))
