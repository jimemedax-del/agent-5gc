"""Application-owned goals and bound documents for the TCP composition adapter."""
from datetime import datetime
from typing import Literal
from pydantic import Field
from .live_contracts import PolicyDemand
from .schemas import Contract,ModelUsage,Session,Source,TimedContract


class ComposeGoal(PolicyDemand):
    service_id: Literal['video-test','download-test'] | None=None


class ComposeExtraction(Contract):
    scope: Literal['controlled_tcp_composition'] | None=None
    scope_source: Source | None=None
    requests: tuple[ComposeGoal,...]=()
    ambiguities: tuple[str,...]=()
    unsupported_goals: tuple[Source,...]=()


class ComposeReply(ModelUsage):
    extraction: ComposeExtraction


class ComposeClock(TimedContract):
    observed_at: datetime
    domain: Literal['vm1','injected_fixture']
    release_id: str


class ComposeObservation(TimedContract):
    ref: str
    observed_at: datetime
    expires_at: datetime
    release_id: str
    document: dict


class ComposePlan(TimedContract):
    ref: str
    requirement_ref: str
    requirement_version: int=Field(ge=1)
    observation_ref: str
    expires_at: datetime
    release_id: str
    document: dict


class ComposeSession(Session):
    mode: Literal['real_model_compose']='real_model_compose'
    requirement: ComposeExtraction | None=None
    observation: ComposeObservation | None=None
    plan: ComposePlan | None=None
