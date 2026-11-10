"""F4 state persists initial goals, bounded concession, and one changed plan."""
from typing import Literal
from .compose_contracts import ComposeExtraction,ComposeReply,ComposeSession,ComposeObservation,ComposePlan
from .schemas import Source,Contract


class OnlineReceipt(Contract):
    operation_id: str
    update_ref: str
    status: Literal['accepted']


class OnlineExtraction(ComposeExtraction):
    concession_source: Source | None=None


class OnlineReply(ComposeReply):
    extraction: OnlineExtraction


class OnlineSession(ComposeSession):
    mode: Literal['real_model_online']='real_model_online'
    requirement: OnlineExtraction | None=None
    initial_requirement: OnlineExtraction | None=None
    update_observation: ComposeObservation | None=None
    update_plan: ComposePlan | None=None
    update_claimed: bool=False
    update_receipt: dict | None=None
