"""Strict v1 Pydantic contracts aligned with docs/接口约定.md."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import Field, model_validator

from ..schemas import Contract, fingerprint

FunctionKind = Literal['identify', 'steer', 'video_process', 'assure']
UserSlot = Literal['ue1', 'ue2']
BusinessType = Literal['video', 'large_transfer']
Direction = Literal['uplink', 'downlink']
SupportStatus = Literal['verified_supported', 'unverified', 'unsupported']
CollectionStatus = Literal['complete', 'partial', 'unavailable']
ObservationMode = Literal['observed', 'fixture']
ValidationStatus = Literal['passed', 'clarify', 'rejected', 'deferred']


def _ensure_aware(value: datetime, label: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f'{label} must be timezone-aware')


def _unique_strings(values: tuple[str, ...], label: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f'{label} must not contain duplicates')


def make_ref(prefix: str, payload: dict[str, Any] | Contract) -> str:
    if isinstance(payload, Contract):
        digest = fingerprint(payload)[:24]
    else:
        import hashlib
        import json

        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False).encode('utf-8')
        digest = hashlib.sha256(encoded).hexdigest()[:24]
    return f'{prefix}:{digest}'


# ---------------------------------------------------------------------------
# 1. Business Intent & Input (接口约定 §1, §3)
# ---------------------------------------------------------------------------


class SourceRef(Contract):
    kind: Literal['user_message', 'confirmed_context']
    ref: str = Field(min_length=1)
    quote: str | None = None

    @model_validator(mode='after')
    def user_message_requires_quote(self):
        if self.kind == 'user_message' and (self.quote is None or not self.quote.strip()):
            raise ValueError('user_message source must carry a non-empty verbatim quote')
        return self


class DestinationSpec(Contract):
    location: str | None = None
    requirement: Literal['required', 'preferred'] | None = None


class BandwidthTarget(Contract):
    direction: Direction | None = None
    min_mbps: float | None = Field(default=None, gt=0)
    max_mbps: float | None = Field(default=None, gt=0)

    @model_validator(mode='after')
    def bounds_valid(self):
        if self.min_mbps is None and self.max_mbps is None:
            raise ValueError('BandwidthTarget requires at least one of min_mbps or max_mbps')
        if self.min_mbps is not None and self.max_mbps is not None and self.min_mbps > self.max_mbps:
            raise ValueError('min_mbps must be <= max_mbps')
        return self


class LatencyTarget(Contract):
    limit_ms: float | None = Field(default=None, gt=0)
    measurement: Literal['one_way', 'rtt', 'request_response'] | None = None
    statistic: Literal['mean', 'p95', 'p99', 'max'] | None = None
    path_ref: str | None = None


class PacketLossTarget(Contract):
    limit_percent: float | None = Field(default=None, ge=0, le=100)
    direction: Direction | None = None
    path_ref: str | None = None


class BusinessIntent(Contract):
    service_id: str | None = Field(default=None, pattern=r'^[a-z][a-z0-9-]{0,63}$')
    user_slot: UserSlot | None = None
    business: BusinessType | None = None
    destination: DestinationSpec | None = None
    bandwidth_targets: tuple[BandwidthTarget, ...] = ()
    latency_target: LatencyTarget | None = None
    packet_loss_target: PacketLossTarget | None = None
    qualitative_goals: tuple[str, ...] = ()
    sources: dict[str, tuple[SourceRef, ...]] = Field(default_factory=dict)

    @model_validator(mode='after')
    def check_sources_nonempty(self):
        for pointer, refs in self.sources.items():
            if not pointer.startswith('/'):
                raise ValueError('sources keys must be RFC 6901 JSON pointers starting with "/"')
            if not refs:
                raise ValueError(f'sources[{pointer}] must be non-empty')
        return self


class UserMessageRecord(Contract):
    id: str = Field(min_length=1)
    text: str = Field(min_length=1, max_length=8000)


class IntentInput(Contract):
    version: Literal['r3-intent-input-v1'] = 'r3-intent-input-v1'
    input_ref: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    messages: tuple[UserMessageRecord, ...] = Field(min_length=1)
    request_message_ids: tuple[str, ...] = ()
    confirmed_contexts: tuple[dict[str, Any], ...] = ()
    intent_updates: tuple[dict[str, Any], ...] = ()
    current_intent_refs: tuple[str, ...] = ()
    reference_records: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode='after')
    def validate_message_refs(self):
        ids = tuple(m.id for m in self.messages)
        _unique_strings(ids, 'messages.id')
        _unique_strings(self.request_message_ids, 'request_message_ids')
        id_set = set(ids)
        missing = [mid for mid in self.request_message_ids if mid not in id_set]
        if missing:
            raise ValueError(f'request_message_ids not found in messages: {missing}')
        return self


# ---------------------------------------------------------------------------
# 2. Function Catalog (接口约定 §5)
# ---------------------------------------------------------------------------


class CapabilityEntry(Contract):
    id: str = Field(min_length=1)
    support_status: SupportStatus
    contract_ref: str | None = None
    evidence_refs: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()

    @model_validator(mode='after')
    def check_contract_binding(self):
        if self.support_status == 'verified_supported' and not self.evidence_refs:
            raise ValueError(f'verified_supported capability {self.id} requires evidence_refs')
        if self.contract_ref is None and self.support_status == 'verified_supported':
            raise ValueError(f'verified_supported capability {self.id} requires contract_ref')
        return self


class ContractRecord(Contract):
    role: Literal['input', 'output', 'configuration', 'capability']
    function_id: str = Field(min_length=1)
    implementation_ref: str | None = None
    content: dict[str, Any]


class FunctionCatalogEntry(Contract):
    id: str = Field(pattern=r'^[a-z][a-z0-9-]{0,63}$')
    kind: FunctionKind
    requires: tuple[FunctionKind, ...] = ()
    allowed_nodes: tuple[str, ...] = ()
    preferred_node: str | None = None
    implementation_ref: str | None = None
    input_contract_ref: str | None = None
    output_contract_ref: str | None = None
    configuration_contract_ref: str | None = None
    capabilities: tuple[CapabilityEntry, ...] = ()

    @model_validator(mode='after')
    def check_entry(self):
        _unique_strings(self.allowed_nodes, 'allowed_nodes')
        _unique_strings(self.requires, 'requires')
        if self.preferred_node is not None and self.preferred_node not in self.allowed_nodes:
            raise ValueError(f'preferred_node {self.preferred_node} must be in allowed_nodes')
        cap_ids = tuple(c.id for c in self.capabilities)
        _unique_strings(cap_ids, f'{self.id}.capabilities.id')
        return self


class FunctionCatalog(Contract):
    version: Literal['r3-function-catalog-v1'] = 'r3-function-catalog-v1'
    ref: str = Field(min_length=1)
    route: Literal['R3'] = 'R3'
    functions: tuple[FunctionCatalogEntry, ...] = Field(min_length=4, max_length=4)
    contracts: dict[str, ContractRecord] = Field(default_factory=dict)
    unresolved: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()

    @model_validator(mode='after')
    def check_four_acyclic_functions(self):
        ids = tuple(f.id for f in self.functions)
        _unique_strings(ids, 'functions.id')
        kinds = {f.kind for f in self.functions}
        if kinds != {'identify', 'steer', 'video_process', 'assure'}:
            raise ValueError('FunctionCatalog must contain exactly the four R3 function kinds')
        deps = {f.kind: set(f.requires) for f in self.functions}
        remaining = set(deps)
        while remaining:
            ready = {k for k in remaining if not (deps[k] & remaining)}
            if not ready:
                raise ValueError('FunctionCatalog dependencies must be acyclic')
            remaining -= ready
        return self


# ---------------------------------------------------------------------------
# 3. Cluster & Instance Observation Snapshot (接口约定 §6, 附录 B2)
# ---------------------------------------------------------------------------


class NodePressure(Contract):
    memory: bool | None = None
    disk: bool | None = None
    pid: bool | None = None


class NodeItem(Contract):
    name: str = Field(min_length=1)
    uid: str | None = None
    ready: bool | None = None
    pressure: NodePressure | None = None
    unschedulable: bool | None = None
    taints: tuple[dict[str, Any], ...] | None = None
    locations: tuple[str, ...] | None = None
    observed_at: datetime
    evidence_refs: tuple[str, ...] = ()

    @model_validator(mode='after')
    def check_time(self):
        _ensure_aware(self.observed_at, 'NodeItem.observed_at')
        return self


class InstanceItem(Contract):
    instance_id: str = Field(min_length=1)
    function_id: str = Field(min_length=1)
    implementation_ref: str | None = None
    configuration_ref: str | None = None
    runtime_bindings: tuple[dict[str, Any], ...] | None = None
    node_bindings: tuple[dict[str, Any], ...] | None = None
    state: Literal['ready', 'not_ready', 'unknown']
    observed_at: datetime
    evidence_refs: tuple[str, ...] = ()

    @model_validator(mode='after')
    def check_time(self):
        _ensure_aware(self.observed_at, 'InstanceItem.observed_at')
        return self


class UeSessionItem(Contract):
    user_slot: UserSlot
    supi: str | None = None
    ue_runtime_binding: dict[str, Any] | None = None
    registration_state: Literal['registered', 'not_registered', 'unknown']
    sessions: tuple[dict[str, Any], ...] | None = None
    observed_at: datetime
    evidence_refs: tuple[str, ...] = ()

    @model_validator(mode='after')
    def check_time(self):
        _ensure_aware(self.observed_at, 'UeSessionItem.observed_at')
        return self


class ServiceBindingItem(Contract):
    service_id: str = Field(min_length=1)
    binding_ref: str | None = None
    intent_ref: str | None = None
    session_refs: tuple[str, ...] | None = None
    flow_ids: tuple[str, ...] | None = None
    instance_ids: tuple[str, ...] | None = None
    route_binding_refs: tuple[str, ...] | None = None
    policy_refs: tuple[str, ...] | None = None
    observed_at: datetime
    evidence_refs: tuple[str, ...] = ()

    @model_validator(mode='after')
    def check_time(self):
        _ensure_aware(self.observed_at, 'ServiceBindingItem.observed_at')
        return self


class PolicyItem(Contract):
    policy_id: str = Field(min_length=1)
    ref: str | None = None
    kind: Literal['route', 'native_qos']
    backend_ref: str | None = None
    service_ids: tuple[str, ...] | None = None
    session_refs: tuple[str, ...] | None = None
    flow_ids: tuple[str, ...] | None = None
    instance_ids: tuple[str, ...] | None = None
    configuration_ref: str | None = None
    state: Literal['installed', 'partial', 'absent', 'unknown']
    operation_ref: str | None = None
    observed_at: datetime
    evidence_refs: tuple[str, ...] = ()

    @model_validator(mode='after')
    def check_time(self):
        _ensure_aware(self.observed_at, 'PolicyItem.observed_at')
        return self


class CapacityItem(Contract):
    pool_ref: str = Field(min_length=1)
    ref: str = Field(min_length=1)
    owner: dict[str, Any]
    resource: Literal['cpu', 'memory', 'qos_bandwidth']
    unit: Literal['millicores', 'bytes', 'Mbps']
    direction: Direction | None = None
    accounting_contract_ref: str | None = None
    accounting_contract: dict[str, Any] | None = None
    limit: float | None = Field(default=None, ge=0)
    committed: float | None = Field(default=None, ge=0)
    headroom: float | None = None
    allocations: tuple[dict[str, Any], ...] = ()
    observed_at: datetime
    evidence_refs: tuple[str, ...] = ()

    @model_validator(mode='after')
    def check_capacity(self):
        _ensure_aware(self.observed_at, 'CapacityItem.observed_at')
        if (self.accounting_contract_ref is None) != (self.accounting_contract is None):
            raise ValueError('accounting_contract_ref and accounting_contract must be both None or both set')
        if self.resource != 'qos_bandwidth' and self.direction is not None:
            raise ValueError('direction is only valid for qos_bandwidth pools')
        return self


class ObservationCollection(Contract):
    status: CollectionStatus
    scope: dict[str, Any] | None = None
    items: tuple[Any, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()
    flow_records: dict[str, Any] | None = None
    backend_records: dict[str, Any] | None = None

    @model_validator(mode='after')
    def unavailable_must_be_empty(self):
        if self.status == 'unavailable' and self.items:
            raise ValueError('unavailable observation collection must have empty items')
        return self


class ObservationSnapshot(Contract):
    version: Literal['r3-observation-v1'] = 'r3-observation-v1'
    ref: str = Field(min_length=1)
    mode: ObservationMode
    observed_at: datetime
    expires_at: datetime
    nodes: ObservationCollection
    instances: ObservationCollection
    ue_sessions: ObservationCollection
    service_bindings: ObservationCollection
    policies: ObservationCollection
    capacity: ObservationCollection
    issues: tuple[str, ...] = ()

    @model_validator(mode='after')
    def check_times(self):
        _ensure_aware(self.observed_at, 'ObservationSnapshot.observed_at')
        _ensure_aware(self.expires_at, 'ObservationSnapshot.expires_at')
        if self.expires_at <= self.observed_at:
            raise ValueError('expires_at must be strictly later than observed_at')
        return self


# ---------------------------------------------------------------------------
# 4. Model Input / Output / Normalization / Validation (接口约定 §4, §7, §8)
# ---------------------------------------------------------------------------


class ModelInput(Contract):
    version: Literal['r3-model-input-v1'] = 'r3-model-input-v1'
    input_ref: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    intent_input: IntentInput
    catalog: FunctionCatalog
    observation: ObservationSnapshot | None = None

    @model_validator(mode='after')
    def check_session_match(self):
        if self.session_id != self.intent_input.session_id:
            raise ValueError('ModelInput.session_id must match intent_input.session_id')
        return self


class ModelIntentDraft(Contract):
    key: str = Field(min_length=1)
    identity_state: Literal['new', 'existing', 'unresolved']
    service_id: str | None = None
    base_intent_ref: str | None = None
    intent: BusinessIntent
    changes: tuple[dict[str, Any], ...] = ()
    requested_action: Literal['apply', 'stop'] | None = None
    request_mode: Literal['plan_only', 'execute'] | None = None
    action_sources: tuple[SourceRef, ...] = ()


class ChainStepDraft(Contract):
    key: str = Field(min_length=1)
    function_id: str = Field(min_length=1)
    node: str | None = None
    target_location: str | None = None
    activation: Literal['planned', 'deferred']
    capability_ids: tuple[str, ...] = ()
    configuration: dict[str, Any] | None = None
    issue_keys: tuple[str, ...] = ()

    @model_validator(mode='after')
    def deferred_requires_issues(self):
        if self.activation == 'deferred' and not self.issue_keys:
            raise ValueError('deferred step must reference at least one issue_key')
        return self


class ChainDraft(Contract):
    intent_key: str = Field(min_length=1)
    steps: tuple[ChainStepDraft, ...] = Field(min_length=1)


class UnresolvedItem(Contract):
    key: str = Field(min_length=1)
    kind: Literal['clarify', 'unsupported', 'deferred']
    targets: tuple[str, ...] = ()
    message: str = Field(min_length=1)
    sources: tuple[SourceRef, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    question: str | None = None
    required_conditions: tuple[str, ...] = ()


class ModelOutput(Contract):
    version: Literal['r3-model-output-v1'] = 'r3-model-output-v1'
    model_input_ref: str = Field(min_length=1)
    intents: tuple[ModelIntentDraft, ...] = ()
    chains: tuple[ChainDraft, ...] = ()
    unresolved: tuple[UnresolvedItem, ...] = ()


class NormalizedProposal(Contract):
    version: Literal['r3-normalized-proposal-v1'] = 'r3-normalized-proposal-v1'
    ref: str = Field(min_length=1)
    model_input_ref: str = Field(min_length=1)
    model_output_ref: str = Field(min_length=1)
    model_output: ModelOutput
    service_id_map: dict[str, str] = Field(default_factory=dict)
    requests: tuple[dict[str, Any], ...] = ()


class ValidationCheck(Contract):
    rule_id: str = Field(min_length=1)
    required: bool = True
    status: Literal['passed', 'failed', 'not_run']
    issue_keys: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()


class ValidationIssue(Contract):
    key: str = Field(min_length=1)
    kind: Literal['invalid', 'clarify', 'unsupported', 'deferred']
    blocking: bool
    targets: tuple[dict[str, str], ...] = ()
    message: str = Field(min_length=1)
    sources: tuple[SourceRef, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    question: str | None = None
    required_conditions: tuple[str, ...] = ()


class ValidationResult(Contract):
    version: Literal['r3-validation-result-v1'] = 'r3-validation-result-v1'
    ref: str = Field(min_length=1)
    validation_input_ref: str = Field(min_length=1)
    proposal_ref: str = Field(min_length=1)
    model_input_ref: str = Field(min_length=1)
    intent_keys: tuple[str, ...] = ()
    validator_ref: str = Field(min_length=1)
    status: ValidationStatus
    checked_at: datetime
    expires_at: datetime
    checks: tuple[ValidationCheck, ...] = ()
    issues: tuple[ValidationIssue, ...] = ()
    preparation_intent_keys: tuple[str, ...] = ()

    @model_validator(mode='after')
    def check_times_and_qualification(self):
        _ensure_aware(self.checked_at, 'ValidationResult.checked_at')
        _ensure_aware(self.expires_at, 'ValidationResult.expires_at')
        if self.expires_at <= self.checked_at:
            raise ValueError('ValidationResult.expires_at must be later than checked_at')
        if self.status != 'passed' and self.preparation_intent_keys:
            raise ValueError('preparation_intent_keys must be empty unless status is passed')
        return self
