"""Measurement-triggered, once-only feedback; never mutates user requirements."""
from typing import Literal
from pydantic import Field
from .compose_contracts import ComposeExtraction,ComposeReply,ComposeSession,ComposeObservation,ComposePlan
from .schemas import Contract,ModelUsage,Source


class FeedbackExtraction(ComposeExtraction):
    feedback_source: Source | None=None


class FeedbackReply(ComposeReply):
    extraction: FeedbackExtraction


class Diagnosis(Contract):
    observation_ref: str
    action: Literal['maintain','repair','stop']
    reason: Literal['goals_met','owned_config_mismatch','insufficient_evidence','unknown_cause']
    evidence_refs: list[str]=Field(min_length=1,max_length=4)
    explanation: str=Field(min_length=1,max_length=1200)


class DiagnosisReply(ModelUsage):
    diagnosis: Diagnosis


class FeedbackState(Contract):
    status: Literal['sampling','ready','decided','restoring','finished']
    observation: dict | None=None
    action: str | None=None


class FeedbackReceipt(Contract):
    operation_id: str
    decision_ref: str
    status: Literal['accepted']


class FeedbackSession(ComposeSession):
    mode: Literal['real_model_feedback']='real_model_feedback'
    requirement: FeedbackExtraction | None=None
    feedback_observation: ComposeObservation | None=None
    diagnosis: Diagnosis | None=None
    repair_plan: ComposePlan | None=None
    feedback_claimed: bool=False
    decision_receipt: dict | None=None
