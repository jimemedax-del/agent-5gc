"""Draft R3 function-level proposals, independent of R2 rate-mode selection."""
from datetime import datetime
from typing import Literal
from pydantic import Field, model_validator
from .schemas import Contract, Message, ModelUsage, Session, Source, TimedContract

FunctionKind = Literal['identify', 'steer', 'video_process', 'assure']


class FunctionEntry(Contract):
    id: str = Field(pattern=r'^[a-z][a-z0-9-]{0,63}$')
    kind: FunctionKind
    allowed_nodes: tuple[str, ...] = Field(min_length=1)
    preferred_node: str | None
    implementation: str
    verified: bool
    requires: tuple[FunctionKind, ...] = ()
    inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    configuration: tuple[str, ...] = ()
    acceptance: tuple[str, ...] = ()
    candidate_implementations: tuple[str, ...] = ()


class FunctionCatalog(Contract):
    version: Literal['r3-function-catalog-draft-v1']
    route: Literal['R3']
    status: Literal['draft']
    basis: str
    functions: tuple[FunctionEntry, ...] = Field(min_length=4, max_length=4)
    unresolved: tuple[str, ...]
    limitations: tuple[str, ...]

    @model_validator(mode='after')
    def four_functions(self):
        if len({f.id for f in self.functions}) != 4 or {f.kind for f in self.functions} != {'identify', 'steer', 'video_process', 'assure'}:
            raise ValueError('Catalog must describe exactly the four R3 function kinds')
        if any(f.preferred_node and f.preferred_node not in f.allowed_nodes for f in self.functions):
            raise ValueError('Preferred placement must be in allowed draft placements')
        dependencies = {f.kind: set(f.requires) for f in self.functions}
        remaining = set(dependencies)
        while remaining:
            ready = {kind for kind in remaining if not dependencies[kind] & remaining}
            if not ready:
                raise ValueError('Function dependencies must be acyclic')
            remaining -= ready
        if any(len(set(f.allowed_nodes)) != len(f.allowed_nodes) for f in self.functions):
            raise ValueError('Duplicate candidate nodes')
        return self


class FunctionalRequest(Contract):
    service_id: str = Field(pattern=r'^[a-z][a-z0-9-]{0,63}$')
    user_slot: Literal['ue1', 'ue2'] | None = None
    business: Literal['video', 'large_transfer'] | None = None
    destination: Literal['core', 'edge'] | None = None
    min_bandwidth_mbps: float | None = Field(default=None, gt=0)
    max_bandwidth_mbps: float | None = Field(default=None, gt=0)
    max_latency_ms: float | None = Field(default=None, gt=0)
    max_loss_percent: float | None = Field(default=None, ge=0, le=100)
    sources: dict[str, Source]

    @model_validator(mode='after')
    def sourced(self):
        known = {key for key in type(self).model_fields if key not in ('service_id', 'sources') and getattr(self, key) is not None}
        if known != set(self.sources):
            raise ValueError('Every known intent field must cite user text; unknown fields have no sources')
        if self.min_bandwidth_mbps is not None and self.max_bandwidth_mbps is not None and self.min_bandwidth_mbps > self.max_bandwidth_mbps:
            raise ValueError('Bandwidth lower bound exceeds upper bound')
        return self


class SelectedFunction(Contract):
    function_id: str
    node: str
    activation: Literal['planned', 'deferred']
    destination: Literal['core', 'edge'] | None = None


class FunctionalChain(Contract):
    service_id: str
    functions: tuple[SelectedFunction, ...] = Field(min_length=3, max_length=4)


class FunctionalProposal(Contract):
    version: Literal['r3-functional-proposal-draft-v1'] = 'r3-functional-proposal-draft-v1'
    messages_ref: str
    catalog_ref: str
    observation_ref: str
    requests: tuple[FunctionalRequest, ...] = Field(min_length=1, max_length=2)
    chains: tuple[FunctionalChain, ...] = Field(max_length=2)
    ambiguities: tuple[str, ...] = ()
    unsupported_goals: tuple[Source, ...] = ()


class FunctionalReply(ModelUsage):
    proposal: FunctionalProposal


class FunctionalObservation(TimedContract):
    ref: str
    observed_at: datetime
    expires_at: datetime
    mode: Literal['observed', 'fixture']
    node_names: tuple[str, ...]
    ready: bool

    @model_validator(mode='after')
    def coherent(self):
        if self.expires_at <= self.observed_at or len(set(self.node_names)) != len(self.node_names):
            raise ValueError('Observation needs an increasing time window and unique nodes')
        return self


class FunctionalValidation(Contract):
    status: Literal['valid_draft', 'clarify', 'rejected']
    issues: tuple[str, ...]
    pending: tuple[str, ...]
    executable: Literal[False] = False
    native_guarantee_verified: Literal[False] = False


class FunctionInstancePreview(Contract):
    instance_id: str
    function_id: str
    kind: FunctionKind
    node: str
    activation: Literal['planned', 'deferred']
    destination: Literal['core', 'edge'] | None
    depends_on: tuple[str, ...]
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    unresolved_configuration: tuple[str, ...]
    lifecycle: Literal['create_or_reuse_unresolved'] = 'create_or_reuse_unresolved'


class ServicePreview(Contract):
    request: FunctionalRequest
    instances: tuple[FunctionInstancePreview, ...]


class FunctionalDeploymentPreview(Contract):
    version: Literal['r3-functional-deployment-preview-draft-v1'] = 'r3-functional-deployment-preview-draft-v1'
    proposal_ref: str
    catalog_ref: str
    observation_ref: str
    observation_mode: Literal['observed', 'fixture']
    services: tuple[ServicePreview, ...]
    blockers: tuple[str, ...]
    relation: Literal['logical_function_order_not_packet_hops'] = 'logical_function_order_not_packet_hops'
    executable: Literal[False] = False
    native_guarantee_verified: Literal[False] = False


class FunctionalCheckInput(Contract):
    """Portable input for validation; no model credentials or cluster access."""
    version: Literal['r3-functional-check-input-v1'] = 'r3-functional-check-input-v1'
    messages: tuple[Message, ...] = Field(min_length=1)
    observation: FunctionalObservation
    proposal: FunctionalProposal


class FunctionalSession(Session):
    mode: Literal['real_model_functional_preview'] = 'real_model_functional_preview'
    requirement: FunctionalProposal | None = None
    observation: FunctionalObservation | None = None
    plan: FunctionalValidation | None = None
    deployment_preview: FunctionalDeploymentPreview | None = None
