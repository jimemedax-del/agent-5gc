"""Same-evidence fixed feedback control; no task labels or canned network data."""
from .online_baselines import RuleProvider
from ..runtime.feedback_contracts import FeedbackReply,FeedbackExtraction,Diagnosis,DiagnosisReply
from .feedback_workflow import feedback
from ..runtime.schemas import Source


class FeedbackRules:
    def extract_feedback(self,messages,max_tokens):
        original=RuleProvider().extract_online(messages,max_tokens).extraction
        source=next((Source(message_id=m.id,quote=feedback.AUTHORIZATION) for m in messages if feedback.AUTHORIZATION in m.text),None)
        return FeedbackReply(extraction=FeedbackExtraction(**original.model_dump(exclude={'concession_source'}),feedback_source=source),tokens=0)

    def diagnose_feedback(self,requests,observation,max_tokens):
        action,reason=feedback.classify(requests,observation['document'])
        refs=['telemetry_status'] if reason=='insufficient_evidence' else ['configuration','telemetry.ue1','telemetry.ue2']
        return DiagnosisReply(diagnosis=Diagnosis(observation_ref=observation['ref'],action=action,reason=reason,
            evidence_refs=refs,explanation='固定反馈规则依据相同接收计数、配置及目标判断；未知原因不调整。'),tokens=0)

    def close(self):pass
