"""R3 planning, deterministic multi-constraint validation, and bounded local repair (2.2.2 / 2.2.3)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import time
from typing import Any, Protocol

from ..runtime.model_config import DeepSeekSettings
from ..runtime.contracts import Contract
from .contracts import (
    BandwidthTarget,
    BusinessIntent,
    ChainDraft,
    ChainStepDraft,
    DestinationSpec,
    FunctionCatalogEntry,
    LatencyTarget,
    ModelInput,
    ModelIntentDraft,
    ModelOutput,
    NormalizedProposal,
    PacketLossTarget,
    SourceRef,
    UnresolvedItem,
    ValidationCheck,
    ValidationIssue,
    ValidationResult,
    make_ref,
)

VALIDATOR_REF = 'r3-deterministic-validator-v1'
DEFAULT_SHARED_DL_BUDGET_MBPS = 10.0
PROMPT_PATH = Path(__file__).resolve().parents[1] / 'prompts' / 'r3_orchestrator.txt'


class PlannerProvider(Protocol):
    def propose(
        self,
        model_input: ModelInput,
        repair_feedback: tuple[ValidationIssue, ...] = (),
    ) -> ModelOutput: ...


class PlanningAttempt(Contract):
    round_index: int
    proposal_ref: str
    validation_ref: str
    status: str
    issue_count: int
    propose_ms: float = 0.0
    validate_ms: float = 0.0


class PlanningOutcome(Contract):
    proposal: NormalizedProposal
    validation: ValidationResult
    attempts: tuple[PlanningAttempt, ...]
    initial_planning_ms: float = 0.0
    pre_dispatch_validation_ms: float = 0.0
    replan_triggered: bool = False
    replan_rounds: int = 0
    replan_ms: float = 0.0


# ---------------------------------------------------------------------------
# 1. Normalization (接口约定 §7)
# ---------------------------------------------------------------------------


def normalize_proposal(model_input: ModelInput, model_output: ModelOutput) -> NormalizedProposal:
    """Assign deterministic service_ids for new/existing intents without altering chains."""
    output_ref = make_ref('r3-model-output', model_output)
    service_id_map: dict[str, str] = {}
    used_ids: set[str] = set()
    requests: list[dict[str, Any]] = []

    for idx, draft in enumerate(model_output.intents, start=1):
        if draft.identity_state == 'unresolved':
            continue
        if draft.identity_state == 'existing':
            if not draft.service_id:
                raise ValueError(f'existing intent {draft.key} must provide service_id')
            sid = draft.service_id
        else:
            slot = draft.intent.user_slot or 'ue'
            biz = (draft.intent.business or 'svc').replace('_', '-')
            sid = f'svc-{slot}-{biz}-{idx}'
            while sid in used_ids:
                idx += 1
                sid = f'svc-{slot}-{biz}-{idx}'
        if sid in used_ids:
            raise ValueError(f'Duplicate service_id detected during normalization: {sid}')
        used_ids.add(sid)
        service_id_map[draft.key] = sid
        requests.append({
            'intent_key': draft.key,
            'request': draft.intent.model_copy(update={'service_id': sid}).model_dump(mode='json'),
        })

    body = {
        'model_input_ref': model_input.input_ref,
        'model_output_ref': output_ref,
        'service_id_map': service_id_map,
    }
    return NormalizedProposal(
        ref=make_ref('r3-proposal', body),
        model_input_ref=model_input.input_ref,
        model_output_ref=output_ref,
        model_output=model_output,
        service_id_map=service_id_map,
        requests=tuple(requests),
    )


# ---------------------------------------------------------------------------
# 2. Deterministic Multi-Constraint Validation (接口约定 §8 & 2.2.3)
# ---------------------------------------------------------------------------


def _required_dl_mbps(intent: BusinessIntent) -> float:
    """Compute effective downlink budget reservation (max-only reserves max under current PCF mapping)."""
    total = 0.0
    for bw in intent.bandwidth_targets:
        if bw.direction == 'downlink':
            if bw.min_mbps is not None:
                total += bw.min_mbps
            elif bw.max_mbps is not None:
                total += bw.max_mbps
    return total


def _add_issue(
    issues: list[ValidationIssue],
    *,
    kind: str,
    blocking: bool,
    message: str,
    target_doc: str,
    target_path: str,
    question: str | None = None,
    required_conditions: tuple[str, ...] = (),
) -> str:
    key = f'issue-{len(issues) + 1}'
    issues.append(
        ValidationIssue(
            key=key,
            kind=kind,  # type: ignore[arg-type]
            blocking=blocking,
            targets=({'document_ref': target_doc, 'path': target_path},),
            message=message,
            question=question,
            required_conditions=required_conditions,
        )
    )
    return key


def validate_proposal(
    model_input: ModelInput,
    proposal: NormalizedProposal,
    *,
    now: datetime | None = None,
) -> ValidationResult:
    """Validate proposal bindings, sources, catalog rules, node readiness, and shared QoS budget."""
    checked_at = now or datetime.now(timezone.utc)
    output = proposal.model_output
    catalog_by_id: dict[str, FunctionCatalogEntry] = {f.id: f for f in model_input.catalog.functions}
    messages_by_id = {m.id: m.text for m in model_input.intent_input.messages}
    issues: list[ValidationIssue] = []
    checks: list[ValidationCheck] = []

    # Rule 1: ref_binding
    r1_keys: list[str] = []
    if output.model_input_ref != model_input.input_ref or proposal.model_input_ref != model_input.input_ref:
        r1_keys.append(_add_issue(
            issues, kind='invalid', blocking=True,
            message='Proposal model_input_ref does not match ModelInput.input_ref.',
            target_doc=proposal.ref, target_path='/model_input_ref',
        ))
    checks.append(ValidationCheck(rule_id='ref_binding', status='failed' if r1_keys else 'passed', issue_keys=tuple(r1_keys)))

    # Rule 2: observation_fresh
    obs = model_input.observation
    r2_keys: list[str] = []
    obs_ready_for_exec = False
    if obs is None:
        r2_keys.append(_add_issue(
            issues, kind='deferred', blocking=False,
            message='Observation snapshot is missing; execution preparation cannot be granted.',
            target_doc=model_input.input_ref, target_path='/observation',
            required_conditions=('fresh_live_observation',),
        ))
    else:
        if not (obs.observed_at <= checked_at < obs.expires_at):
            r2_keys.append(_add_issue(
                issues, kind='invalid', blocking=True,
                message='Observation snapshot is expired or observed_at is in the future.',
                target_doc=obs.ref, target_path='/expires_at',
            ))
        elif obs.mode == 'observed' and obs.nodes.status == 'complete' and obs.instances.status == 'complete':
            all_nodes_ready = all(getattr(n, 'ready', False) is True for n in obs.nodes.items)
            all_inst_ready = all(getattr(i, 'state', None) == 'ready' for i in obs.instances.items)
            obs_ready_for_exec = all_nodes_ready and all_inst_ready
    checks.append(ValidationCheck(
        rule_id='observation_fresh',
        status='failed' if any(issues[int(k.split('-')[1]) - 1].blocking for k in r2_keys) else 'passed',
        issue_keys=tuple(r2_keys),
    ))

    # Rule 3: intent_sources & completeness
    r3_keys: list[str] = []
    r4_keys: list[str] = []
    for idx, draft in enumerate(output.intents):
        for ptr, refs in draft.intent.sources.items():
            for src in refs:
                if src.kind == 'user_message':
                    text = messages_by_id.get(src.ref)
                    if text is None or (src.quote or '') not in text:
                        r3_keys.append(_add_issue(
                            issues, kind='invalid', blocking=True,
                            message=f'Intent {draft.key} source {ptr} quote is not verbatim in message {src.ref}.',
                            target_doc=proposal.ref, target_path=f'/intents/{idx}/intent/sources',
                        ))
        if draft.intent.user_slot is None or draft.intent.business is None:
            missing = [f for f in ('user_slot', 'business') if getattr(draft.intent, f) is None]
            r4_keys.append(_add_issue(
                issues, kind='clarify', blocking=True,
                message=f'Intent {draft.key} is missing required fields: {", ".join(missing)}.',
                target_doc=proposal.ref, target_path=f'/intents/{idx}',
                question=f'请明确业务 {draft.key} 对应的用户（ue1/ue2）及业务类型（视频/大传输）。',
            ))
    checks.append(ValidationCheck(rule_id='intent_sources', status='failed' if r3_keys else 'passed', issue_keys=tuple(r3_keys)))
    checks.append(ValidationCheck(rule_id='intent_completeness', status='failed' if r4_keys else 'passed', issue_keys=tuple(r4_keys)))

    # Rule 5: chain_and_catalog (structure, ordering, allowed nodes, live node/instance readiness)
    r5_keys: list[str] = []
    intents_by_key = {d.key: d for d in output.intents}
    ready_nodes = {n.name for n in obs.nodes.items if getattr(n, 'ready', False) is True} if (obs and obs.nodes.items) else None
    ready_funcs = {i.function_id for i in obs.instances.items if getattr(i, 'state', None) == 'ready'} if (obs and obs.instances.items) else None

    for c_idx, chain in enumerate(output.chains):
        draft = intents_by_key.get(chain.intent_key)
        if draft is None:
            r5_keys.append(_add_issue(
                issues, kind='invalid', blocking=True,
                message=f'Chain references unknown intent_key {chain.intent_key}.',
                target_doc=proposal.ref, target_path=f'/chains/{c_idx}',
            ))
            continue

        seen_kinds: set[str] = set()
        for s_idx, step in enumerate(chain.steps):
            entry = catalog_by_id.get(step.function_id)
            if entry is None:
                r5_keys.append(_add_issue(
                    issues, kind='invalid', blocking=True,
                    message=f'Unknown function_id {step.function_id} not in catalog.',
                    target_doc=proposal.ref, target_path=f'/chains/{c_idx}/steps/{s_idx}',
                ))
                continue

            if draft.intent.business == 'large_transfer' and entry.kind == 'video_process':
                r5_keys.append(_add_issue(
                    issues, kind='invalid', blocking=True,
                    message='large_transfer chain must not include video_process.',
                    target_doc=proposal.ref, target_path=f'/chains/{c_idx}/steps/{s_idx}',
                ))

            missing_reqs = [req for req in entry.requires if req not in seen_kinds]
            if missing_reqs:
                r5_keys.append(_add_issue(
                    issues, kind='invalid', blocking=True,
                    message=f'Step {step.function_id} requires prior kinds {missing_reqs}.',
                    target_doc=proposal.ref, target_path=f'/chains/{c_idx}/steps/{s_idx}',
                ))

            if step.node is not None and step.node not in entry.allowed_nodes:
                r5_keys.append(_add_issue(
                    issues, kind='invalid', blocking=True,
                    message=f'Node {step.node} is not allowed for {step.function_id}; allowed={list(entry.allowed_nodes)}.',
                    target_doc=proposal.ref, target_path=f'/chains/{c_idx}/steps/{s_idx}/node',
                ))

            if step.activation == 'planned':
                if ready_nodes is not None and step.node is not None and step.node not in ready_nodes:
                    r5_keys.append(_add_issue(
                        issues, kind='deferred', blocking=True,
                        message=f'Node {step.node} for {step.function_id} is not ready in observation.',
                        target_doc=proposal.ref, target_path=f'/chains/{c_idx}/steps/{s_idx}/node',
                        required_conditions=(f'node_ready:{step.node}',),
                    ))
                if ready_funcs is not None and step.function_id not in ready_funcs:
                    r5_keys.append(_add_issue(
                        issues, kind='deferred', blocking=True,
                        message=f'Function instance {step.function_id} is not ready in observation.',
                        target_doc=proposal.ref, target_path=f'/chains/{c_idx}/steps/{s_idx}',
                        required_conditions=(f'instance_ready:{step.function_id}',),
                    ))
            seen_kinds.add(entry.kind)
    checks.append(ValidationCheck(rule_id='chain_and_catalog', status='failed' if r5_keys else 'passed', issue_keys=tuple(r5_keys)))

    # Rule 6: capability_and_budget (uplink/latency/loss boundaries, 1 service/UE, 10 Mbps shared DL pool)
    r6_keys: list[str] = []
    chains_by_intent = {c.intent_key: c for c in output.chains}
    active_assure_slots: dict[str, list[str]] = {}
    total_dl_mbps = 0.0

    budget_limit = DEFAULT_SHARED_DL_BUDGET_MBPS
    pool_limit = DEFAULT_SHARED_DL_BUDGET_MBPS
    pool_allocations: tuple[dict[str, Any], ...] = ()
    if obs and obs.capacity.items:
        dl_pools = [p for p in obs.capacity.items if getattr(p, 'resource', None) == 'qos_bandwidth' and getattr(p, 'direction', None) == 'downlink']
        if dl_pools and dl_pools[0].limit is not None:
            pool_limit = dl_pools[0].limit
            pool_allocations = dl_pools[0].allocations
            budget_limit = dl_pools[0].limit - (dl_pools[0].committed or 0.0)

    for idx, draft in enumerate(output.intents):
        chain = chains_by_intent.get(draft.key)
        assure_step = next((s for s in (chain.steps if chain else ()) if s.function_id == 'native-assurance'), None)
        assure_planned = assure_step is not None and assure_step.activation == 'planned'

        for b_idx, bw in enumerate(draft.intent.bandwidth_targets):
            if bw.direction == 'uplink':
                r6_keys.append(_add_issue(
                    issues, kind='unsupported', blocking=True,
                    message=f'Intent {draft.key} requests uplink bandwidth, which is unsupported by current native QoS.',
                    target_doc=proposal.ref, target_path=f'/intents/{idx}/intent/bandwidth_targets/{b_idx}',
                ))
            elif bw.direction is None:
                r6_keys.append(_add_issue(
                    issues, kind='clarify', blocking=True,
                    message=f'Intent {draft.key} bandwidth target must specify uplink or downlink direction.',
                    target_doc=proposal.ref, target_path=f'/intents/{idx}/intent/bandwidth_targets/{b_idx}',
                    question=f'请明确 {draft.key} 的带宽目标是下行（downlink）还是上行（uplink）。',
                ))

        if draft.intent.latency_target is not None and assure_planned:
            r6_keys.append(_add_issue(
                issues, kind='deferred', blocking=True,
                message=f'Intent {draft.key} requests strict latency SLA, which is unverified on current UPF baseline.',
                target_doc=proposal.ref, target_path=f'/intents/{idx}/intent/latency_target',
                required_conditions=('verified_latency_sla_contract',),
            ))
        if draft.intent.packet_loss_target is not None and assure_planned:
            r6_keys.append(_add_issue(
                issues, kind='deferred', blocking=True,
                message=f'Intent {draft.key} requests packet loss SLA, which is unverified on current UPF baseline.',
                target_doc=proposal.ref, target_path=f'/intents/{idx}/intent/packet_loss_target',
                required_conditions=('verified_packet_loss_sla_contract',),
            ))

        if assure_planned and draft.intent.user_slot:
            active_assure_slots.setdefault(draft.intent.user_slot, []).append(draft.key)
            total_dl_mbps += _required_dl_mbps(draft.intent)

    for slot, keys in active_assure_slots.items():
        if len(keys) > 1:
            r6_keys.append(_add_issue(
                issues, kind='unsupported', blocking=True,
                message=f'User {slot} has multiple concurrent native-assurance intents ({keys}); max 1 per PDU session.',
                target_doc=proposal.ref, target_path='/intents',
            ))

    releasable_mbps = sum(
        float(a.get('committed_mbps') or 0.0)
        for a in pool_allocations
        if a.get('user_slot') in active_assure_slots
    )
    effective_budget = min(pool_limit, budget_limit + releasable_mbps)

    if total_dl_mbps > effective_budget + 1e-9:
        r6_keys.append(_add_issue(
            issues, kind='invalid', blocking=True,
            message=f'Total planned downlink reservation {total_dl_mbps:.2f} Mbps exceeds available shared budget {effective_budget:.2f} Mbps.',
            target_doc=proposal.ref, target_path='/chains',
        ))
    checks.append(ValidationCheck(rule_id='capability_and_budget', status='failed' if r6_keys else 'passed', issue_keys=tuple(r6_keys)))

    # Aggregate status per 接口约定 §8: invalid/unsupported -> rejected > clarify > deferred > passed
    blocking_kinds = {i.kind for i in issues if i.blocking}
    if blocking_kinds & {'invalid', 'unsupported'}:
        status = 'rejected'
    elif 'clarify' in blocking_kinds:
        status = 'clarify'
    elif 'deferred' in blocking_kinds:
        status = 'deferred'
    else:
        status = 'passed'

    prep_keys: tuple[str, ...] = ()
    if status == 'passed' and obs_ready_for_exec:
        prep_keys = tuple(
            d.key for d in output.intents
            if d.identity_state in ('new', 'existing')
            and d.requested_action in ('apply', 'stop')
            and d.request_mode == 'execute'
        )

    expires_at = min(obs.expires_at, checked_at + timedelta(seconds=120)) if (obs and obs.expires_at > checked_at) else (checked_at + timedelta(seconds=120))
    val_input_ref = make_ref('r3-val-in', {'proposal_ref': proposal.ref, 'model_input_ref': model_input.input_ref})
    return ValidationResult(
        ref=make_ref('r3-val', {'val_input_ref': val_input_ref, 'status': status, 'issues': [i.message for i in issues]}),
        validation_input_ref=val_input_ref,
        proposal_ref=proposal.ref,
        model_input_ref=model_input.input_ref,
        intent_keys=tuple(d.key for d in output.intents),
        validator_ref=VALIDATOR_REF,
        status=status,
        checked_at=checked_at,
        expires_at=expires_at,
        checks=tuple(checks),
        issues=tuple(issues),
        preparation_intent_keys=prep_keys,
    )


# ---------------------------------------------------------------------------
# 3. Bounded Conflict Localization & Local Repair Loop (本子 2.2.3)
# ---------------------------------------------------------------------------


def _is_repairable(validation: ValidationResult) -> bool:
    """Repair only structural/placement/chain conflicts; never invent missing user facts or fake unsupported caps."""
    blocking = [i for i in validation.issues if i.blocking]
    if not blocking:
        return False
    return all(i.kind == 'invalid' and ('Node ' in i.message or 'requires prior kinds' in i.message or 'must not include' in i.message) for i in blocking)


def plan_with_repair(
    model_input: ModelInput,
    provider: PlannerProvider,
    *,
    max_repairs: int = 2,
    now: datetime | None = None,
) -> PlanningOutcome:
    """Run propose -> normalize -> validate with bounded local repair on fixable placement/chain conflicts."""
    attempts: list[PlanningAttempt] = []
    feedback: tuple[ValidationIssue, ...] = ()
    proposal: NormalizedProposal | None = None
    validation: ValidationResult | None = None

    for round_idx in range(1, max_repairs + 2):
        t_prop = time.perf_counter()
        raw_output = provider.propose(model_input, repair_feedback=feedback)
        proposal = normalize_proposal(model_input, raw_output)
        propose_ms = round((time.perf_counter() - t_prop) * 1000.0, 2)

        t_val = time.perf_counter()
        validation = validate_proposal(model_input, proposal, now=now)
        validate_ms = round((time.perf_counter() - t_val) * 1000.0, 2)

        attempts.append(
            PlanningAttempt(
                round_index=round_idx,
                proposal_ref=proposal.ref,
                validation_ref=validation.ref,
                status=validation.status,
                issue_count=len(validation.issues),
                propose_ms=propose_ms,
                validate_ms=validate_ms,
            )
        )
        if validation.status == 'passed' or round_idx > max_repairs or not _is_repairable(validation):
            break
        feedback = tuple(i for i in validation.issues if i.blocking)

    assert proposal is not None and validation is not None
    first = attempts[0]
    replan_attempts = attempts[1:]
    replan_ms = round(sum(a.propose_ms + a.validate_ms for a in replan_attempts), 2)
    return PlanningOutcome(
        proposal=proposal,
        validation=validation,
        attempts=tuple(attempts),
        initial_planning_ms=first.propose_ms,
        pre_dispatch_validation_ms=first.validate_ms,
        replan_triggered=bool(replan_attempts),
        replan_rounds=len(replan_attempts),
        replan_ms=replan_ms,
    )


# ---------------------------------------------------------------------------
# 4. Built-in Providers: Deterministic Rule Baseline & DeepSeek Adapter
# ---------------------------------------------------------------------------


class RuleBaselinePlanner:
    """Deterministic rule planner for offline tests and LLM-vs-rule baseline comparison."""

    def propose(
        self,
        model_input: ModelInput,
        repair_feedback: tuple[ValidationIssue, ...] = (),
    ) -> ModelOutput:
        catalog = {f.kind: f for f in model_input.catalog.functions}
        intents: list[ModelIntentDraft] = []
        chains: list[ChainDraft] = []
        unresolved: list[UnresolvedItem] = []

        for idx, msg in enumerate(model_input.intent_input.messages, start=1):
            text = msg.text
            key = f'intent-{idx}'
            slot_m = re.search(r'\b(ue[12])\b', text, re.I)
            user_slot = slot_m.group(1).lower() if slot_m else None

            biz_m = re.search(r'(视频|video|大传输|文件传输|大文件|large[_\s-]?transfer)', text, re.I)
            business = None
            if biz_m:
                token = biz_m.group(1).lower()
                business = 'video' if token in ('视频', 'video') else 'large_transfer'

            sources: dict[str, tuple[SourceRef, ...]] = {}
            if slot_m:
                sources['/user_slot'] = (SourceRef(kind='user_message', ref=msg.id, quote=slot_m.group(0)),)
            if biz_m:
                sources['/business'] = (SourceRef(kind='user_message', ref=msg.id, quote=biz_m.group(0)),)

            dest = None
            dest_m = re.search(r'(边缘|edge|核心|core)', text, re.I)
            if dest_m:
                loc = 'edge' if dest_m.group(1).lower() in ('边缘', 'edge') else 'core'
                dest = DestinationSpec(location=loc, requirement='required')
                sources['/destination/location'] = (SourceRef(kind='user_message', ref=msg.id, quote=dest_m.group(0)),)

            bw_targets: list[BandwidthTarget] = []
            bw_m = re.search(
                r'(上行|uplink|下行|downlink)[^\d]{0,8}?(上限|不超过|最多|限制在|至少|最低|保障|不低于)?\s*(\d+(?:\.\d+)?)\s*(mbps|m\b)',
                text, re.I,
            ) or re.search(
                r'()(上限|不超过|最多|限制在|至少|最低|保障|不低于)?\s*(\d+(?:\.\d+)?)\s*(mbps|m\b)',
                text, re.I,
            )
            if bw_m:
                dir_tok = (bw_m.group(1) or '').lower()
                direction = 'uplink' if dir_tok in ('上行', 'uplink') else ('downlink' if dir_tok in ('下行', 'downlink') else None)
                bound_tok = bw_m.group(2) or ''
                val = float(bw_m.group(3))
                if bound_tok in ('上限', '不超过', '最多', '限制在'):
                    bw_targets.append(BandwidthTarget(direction=direction, max_mbps=val))
                else:
                    bw_targets.append(BandwidthTarget(direction=direction, min_mbps=val))
                sources['/bandwidth_targets/0'] = (SourceRef(kind='user_message', ref=msg.id, quote=bw_m.group(0).strip()),)

            lat_target = None
            lat_m = re.search(r'(时延|延迟|latency)[^\d]{0,8}(\d+(?:\.\d+)?)\s*ms', text, re.I)
            if lat_m:
                lat_target = LatencyTarget(limit_ms=float(lat_m.group(2)))
                sources['/latency_target/limit_ms'] = (SourceRef(kind='user_message', ref=msg.id, quote=lat_m.group(0)),)

            loss_target = None
            loss_m = re.search(r'(丢包(?:率)?|loss)[^\d]{0,8}(\d+(?:\.\d+)?)\s*[%％]', text, re.I)
            if loss_m:
                loss_target = PacketLossTarget(limit_percent=float(loss_m.group(2)))
                sources['/packet_loss_target/limit_percent'] = (SourceRef(kind='user_message', ref=msg.id, quote=loss_m.group(0)),)

            intent = BusinessIntent(
                user_slot=user_slot,  # type: ignore[arg-type]
                business=business,  # type: ignore[arg-type]
                destination=dest,
                bandwidth_targets=tuple(bw_targets),
                latency_target=lat_target,
                packet_loss_target=loss_target,
                sources=sources,
            )
            action_src = (SourceRef(kind='user_message', ref=msg.id, quote=text),)
            if user_slot is None or business is None:
                unresolved.append(UnresolvedItem(
                    key=f'u-{idx}', kind='clarify', targets=(f'/intents/{idx - 1}',),
                    message='Missing user_slot or business type.',
                    question='请明确业务对应的 UE（ue1/ue2）及业务类型（视频/大传输）。',
                ))
                intents.append(ModelIntentDraft(
                    key=key, identity_state='unresolved', intent=intent,
                    requested_action='apply', request_mode='execute', action_sources=action_src,
                ))
                continue

            intents.append(ModelIntentDraft(
                key=key, identity_state='new', intent=intent,
                requested_action='apply', request_mode='execute', action_sources=action_src,
            ))

            steps: list[ChainStepDraft] = [
                ChainStepDraft(
                    key=f'{key}-identify', function_id=catalog['identify'].id,
                    node=catalog['identify'].preferred_node, activation='planned',
                    capability_ids=('http1_content_classification',),
                ),
                ChainStepDraft(
                    key=f'{key}-steer', function_id=catalog['steer'].id,
                    node=catalog['steer'].preferred_node,
                    target_location='edge' if business == 'video' else (dest.location if dest and dest.location else 'core'),
                    activation='planned', capability_ids=('http1_post_core_edge_steering',),
                ),
            ]
            if business == 'video':
                steps.append(ChainStepDraft(
                    key=f'{key}-video', function_id=catalog['video_process'].id,
                    node=catalog['video_process'].preferred_node, activation='planned',
                    capability_ids=('mp4_h264_320x180_aac_preserve',),
                ))
            steps.append(ChainStepDraft(
                key=f'{key}-assure', function_id=catalog['assure'].id,
                node=catalog['assure'].preferred_node, activation='planned',
                capability_ids=('downlink_bandwidth_native_qos',),
            ))
            chains.append(ChainDraft(intent_key=key, steps=tuple(steps)))

        return ModelOutput(
            model_input_ref=model_input.input_ref,
            intents=tuple(intents),
            chains=tuple(chains),
            unresolved=tuple(unresolved),
        )


class DeepSeekPlanner:
    """Thin LLM adapter reusing DeepSeekSettings and strict ModelOutput JSON validation."""

    def __init__(self, settings: DeepSeekSettings, client: Any = None, prompt_path: Path = PROMPT_PATH):
        self.settings = settings
        self.prompt_text = prompt_path.read_text(encoding='utf-8')
        if client is None:
            from openai import OpenAI

            client = OpenAI(
                api_key=settings.api_key.get_secret_value(),
                base_url=settings.base_url,
                timeout=max(settings.timeout_seconds, 60.0),
                max_retries=1,
            )
        self.client = client

    def _compact_model_input(self, model_input: ModelInput) -> dict[str, Any]:
        """裁剪冗余的底层证据哈希与载体细节，保留规划所需的全部事实与 ref，防止思考模型耗尽输出预算。"""
        obs = model_input.observation
        obs_view = None
        if obs is not None:
            obs_view = {
                'ref': obs.ref,
                'mode': obs.mode,
                'observed_at': obs.observed_at.isoformat(),
                'expires_at': obs.expires_at.isoformat(),
                'nodes': [
                    {'name': n.name, 'ready': n.ready, 'locations': list(n.locations or ())}
                    for n in obs.nodes.items
                ],
                'instances': [
                    {'instance_id': i.instance_id, 'function_id': i.function_id, 'state': i.state}
                    for i in obs.instances.items
                ],
                'capacity': [
                    {'pool_ref': c.pool_ref, 'resource': c.resource, 'direction': c.direction, 'limit': c.limit, 'committed': c.committed}
                    for c in obs.capacity.items
                ],
            }
        cat_view = {
            'ref': model_input.catalog.ref,
            'functions': [
                {
                    'id': f.id, 'kind': f.kind, 'requires': list(f.requires),
                    'allowed_nodes': list(f.allowed_nodes), 'preferred_node': f.preferred_node,
                    'capabilities': [{'id': c.id, 'support_status': c.support_status} for c in f.capabilities],
                }
                for f in model_input.catalog.functions
            ],
        }
        return {
            'version': model_input.version,
            'input_ref': model_input.input_ref,
            'session_id': model_input.session_id,
            'intent_input': model_input.intent_input.model_dump(mode='json'),
            'catalog': cat_view,
            'observation': obs_view,
        }

    @staticmethod
    def _strip_json_fences(raw: str) -> str:
        text = raw.strip()
        if text.startswith('```'):
            text = re.sub(r'^```[a-zA-Z0-9_-]*\s*', '', text)
            text = re.sub(r'\s*```$', '', text)
        return text.strip()

    def propose(
        self,
        model_input: ModelInput,
        repair_feedback: tuple[ValidationIssue, ...] = (),
    ) -> ModelOutput:
        user_payload: dict[str, Any] = {'model_input': self._compact_model_input(model_input)}
        if repair_feedback:
            user_payload['repair_feedback'] = [i.model_dump(mode='json') for i in repair_feedback]
        messages: list[dict[str, str]] = [
            {'role': 'system', 'content': self.prompt_text},
            {'role': 'user', 'content': json.dumps(user_payload, ensure_ascii=False)},
        ]
        last_err: Exception | None = None
        for attempt in range(2):
            response = self.client.chat.completions.create(
                model=self.settings.model,
                messages=messages,
                response_format={'type': 'json_object'},
                max_tokens=max(self.settings.max_output_tokens, 8192),
                stream=False,
            )
            choice = response.choices[0]
            content = self._strip_json_fences(choice.message.content or '')
            if not content:
                last_err = ValueError(f'DeepSeek 返回空正文（finish_reason={getattr(choice, "finish_reason", None)}）')
                continue
            try:
                return ModelOutput.model_validate_json(content)
            except Exception as exc:
                last_err = exc
                if attempt == 0:
                    messages.append({'role': 'assistant', 'content': content})
                    messages.append({
                        'role': 'user',
                        'content': (
                            '你刚才输出的 JSON 未通过 r3-model-output-v1 Schema 校验，请严格根据以下错误修正后仅重新输出合法 JSON'
                            '（特别注意 unresolved 每项必须含 key 且 kind 只能是 clarify/unsupported/deferred）：\n'
                            + str(exc)[:1200]
                        ),
                    })
                    continue
                raise
        assert last_err is not None
        raise last_err
