"""Persistent measurement -> diagnosis -> bounded repair -> independent recheck."""
from datetime import datetime
import importlib.util
from pathlib import Path
from uuid import uuid4
from .compose_tools import policy,ComposeTools
from ..runtime.compose_contracts import ComposeObservation,ComposePlan
from .compose_requirements import assess
from ..runtime.feedback_contracts import FeedbackReply,FeedbackSession,FeedbackState,FeedbackReceipt,DiagnosisReply
from .feedback_view import diagnosis_evidence
from ..runtime.live_contracts import OperationSnapshot
from ..runtime.schemas import Budget,Phase,Check,OperationResult,fingerprint
from ..runtime.workflow import Workflow,StopRun,CallFailed

_item=importlib.util.spec_from_file_location('feedback_application_policy',Path(__file__).resolve().parents[3]/'scripts/cnf-feedback-policy.py')
feedback=importlib.util.module_from_spec(_item);_item.loader.exec_module(feedback)


class FeedbackTools(ComposeTools):
    @staticmethod
    def execution_payload(plan,observation):
        return {'requests':plan.document['requests'],'observation':observation.document,'plan':plan.document,
            'mode':'feedback','authorization':feedback.AUTHORIZATION}

    def preview_policy(self,requirement,version,observation):
        doc=self.transport.call('online_preview',{'requests':self.batch(requirement),'observation':observation.document})
        return ComposePlan(ref=doc['plan_ref'],requirement_ref=fingerprint(requirement),requirement_version=version,
            observation_ref=observation.ref,expires_at=datetime.fromisoformat(doc['expires_at']),release_id=observation.release_id,document=doc)

    def execute_experiment(self,operation_id,plan,observation):
        return OperationSnapshot.model_validate(self.transport.call('feedback_start',{'operation_id':operation_id,
            'requests':plan.document['requests'],'observation':observation.document,'plan':plan.document,'authorization':feedback.AUTHORIZATION}))

    def observe_feedback(self,operation_id):
        return FeedbackState.model_validate(self.transport.call('feedback_observe',{'operation_id':operation_id}))

    def submit_feedback(self,operation_id,diagnosis,observation,plan):
        return FeedbackReceipt.model_validate(self.transport.call('feedback_submit',{'operation_id':operation_id,
            'decision':diagnosis.model_dump(mode='json'),'observation':observation.document,'plan':plan.document if plan else None}))


class FeedbackWorkflow(Workflow):
    def create(self,budget=None):
        budget=budget or Budget(model_calls=4,queries=80,experiments=1,steps=110,tokens=65536,elapsed_seconds=900)
        if budget.experiments!=1:raise ValueError('One feedback transaction')
        return self.memory.create(FeedbackSession(id=uuid4().hex,budget=budget))

    def advance(self,session_id,text=None):
        session=self.memory.load(session_id)
        if session.operation_id:
            if text is not None:raise ValueError('Feedback goals are immutable; reconcile the original operation')
            if session.result:return session
            try:return self._reconcile(session)
            except StopRun as stopped:return stopped.session
            except CallFailed as failed:return self._save(failed.session,'feedback_query_unknown',phase=Phase.UNKNOWN)
        return super().advance(session_id,text)

    def _bound(self,session,plan,obs,at):
        policy.need(plan.requirement_ref==fingerprint(session.requirement) and plan.requirement_version==session.requirement_version
            and plan.observation_ref==obs.ref and plan.release_id==obs.release_id,'Feedback plan binding differs')
        policy.validate(plan.document,self.tools.batch(session.requirement),obs.document,shared=True,at=at)

    def _run(self,session):
        if session.mode!='real_model_feedback':self._stop(session,Phase.FAILED,'Feedback mode mismatch')
        for attempt in range(2):
            try:
                session,reply=self._call(session,Phase.EXTRACTING,'extract_feedback','model_calls',lambda:FeedbackReply.model_validate(
                    self.provider.extract_feedback(session.messages,session.budget.tokens-session.usage.tokens)))
                break
            except CallFailed as failed:
                session=failed.session
                if attempt or str(failed.__cause__) not in ('invalid_structured_output','incomplete_model_response'):raise
                session=self._save(session,'feedback_prewrite_format_retry')
        session=self._save(session,'feedback_goals',requirement=reply.extraction)
        decision,notes=assess(session.requirement,session.messages,online=True)
        if decision!='ready':self._stop(session,Phase.WAITING if decision=='clarify' else Phase.REJECTED,*notes)
        source=session.requirement.feedback_source;texts={m.id:m.text for m in session.messages}
        if not (source and source.message_id in texts and source.quote in texts[source.message_id] and feedback.AUTHORIZATION in source.quote):
            self._stop(session,Phase.REJECTED,'缺少本事务一次反馈纠偏的明确授权')
        try:feedback.validate_goals(self.tools.batch(session.requirement))
        except ValueError as error:self._stop(session,Phase.REJECTED,str(error))
        for attempt in range(2):
            try:
                session,obs=self._call(session,Phase.INSPECTING,'inspect_feedback','queries',self.tools.inspect_network)
                break
            except CallFailed as failed:
                session=failed.session
                if attempt:raise
                # This call is read-only and no operation has been claimed. A second
                # fresh inspection never replays a transaction or weakens its checks.
                session=self._save(session,'feedback_prewrite_inspection_recheck')
        session=self._save(session,'feedback_initial_observation',observation=obs)
        session,plan=self._call(session,Phase.PLANNING,'preview_feedback','queries',lambda:self.tools.preview_policy(session.requirement,session.requirement_version,obs))
        session,clock=self._call(session,Phase.PLANNING,'read_feedback_clock','queries',lambda:self.tools.read_clock(self.now))
        try:self._bound(session,plan,obs,clock.observed_at)
        except (ValueError,KeyError,TypeError):self._stop(session,Phase.REJECTED,'反馈初始方案与目标/现场不符')
        session=self._save(session,'feedback_initial_plan',plan=plan)
        op=uuid4().hex
        try:session,snap=self._call(session,Phase.EXECUTING,'start_feedback','experiments',lambda:self.tools.execute_experiment(op,plan,obs),operation_id=op)
        except CallFailed as failed:return self._save(failed.session,'feedback_start_unknown',phase=Phase.UNKNOWN)
        return self._receive(session,snap)

    def _reconcile(self,session):
        session,snap=self._call(session,Phase.RECONCILING,'get_feedback_result','queries',lambda:self.tools.get_operation_result(session.operation_id))
        if snap.status=='completed':return self._receive(session,snap)
        if snap.status!='running':return self._save(session,'feedback_worker_unknown',phase=Phase.UNKNOWN)
        if session.feedback_claimed:return self._save(session,'feedback_pending',phase=Phase.EXECUTING)
        session,state=self._call(session,Phase.INSPECTING,'observe_feedback','queries',lambda:self.tools.observe_feedback(session.operation_id))
        if state.status!='ready':return self._save(session,'feedback_sampling',phase=Phase.EXECUTING)
        doc=state.observation
        try:
            policy.need(doc['bindings']==session.observation.document['bindings'] and doc['fixture_ref']==session.observation.document['fixture_ref'],'Feedback identity changed')
            obs=ComposeObservation(ref=policy.digest(doc),observed_at=datetime.fromisoformat(doc['observed_at']),
                expires_at=datetime.fromisoformat(doc['expires_at']),release_id=session.observation.release_id,document=doc)
            session=self._save(session,'feedback_evidence',feedback_observation=obs)
            # Claim the single diagnosis round before a model call; failed/lost replies cannot loop.
            session=self._save(session,'feedback_round_claimed',feedback_claimed=True)
            model_view={'ref':obs.ref,'document':diagnosis_evidence(doc)}
            session=self.memory.save(session,'feedback_model_view',model_view)
            session,reply=self._call(session,Phase.INTERPRETING,'diagnose_feedback','model_calls',lambda:DiagnosisReply.model_validate(
                self.provider.diagnose_feedback(self.tools.batch(session.requirement),model_view,session.budget.tokens-session.usage.tokens)))
            session=self._save(session,'feedback_diagnosis',diagnosis=reply.diagnosis)
            session,clock=self._call(session,Phase.PLANNING,'read_feedback_clock','queries',lambda:self.tools.read_clock(self.now))
            feedback.validate_decision(reply.diagnosis.model_dump(),self.tools.batch(session.requirement),doc,session.operation_id,at=clock.observed_at)
            plan=None
            if reply.diagnosis.action=='repair':
                session,plan=self._call(session,Phase.PLANNING,'preview_repair','queries',lambda:self.tools.preview_policy(session.requirement,session.requirement_version,obs))
                session,clock=self._call(session,Phase.PLANNING,'read_repair_clock','queries',lambda:self.tools.read_clock(self.now))
                self._bound(session,plan,obs,clock.observed_at)
                session=self._save(session,'feedback_repair_plan',repair_plan=plan)
            session,receipt=self._call(session,Phase.EXECUTING,'submit_feedback','queries',lambda:self.tools.submit_feedback(session.operation_id,reply.diagnosis,obs,plan))
            expected={'decision':reply.diagnosis.model_dump(),'observation':doc,'plan':plan.document if plan else None}
            policy.need(receipt.operation_id==session.operation_id and receipt.decision_ref==policy.digest(expected),'Feedback receipt differs')
            return self._save(session,'feedback_receipt',phase=Phase.EXECUTING,decision_receipt=receipt.model_dump())
        except CallFailed as failed:
            return self._save(failed.session,'feedback_reply_unknown',phase=Phase.UNKNOWN,notes=('反馈调用失败；只查询原事务，不重放诊断或调整',))
        except (ValueError,KeyError,TypeError) as error:
            return self._save(session,'feedback_diagnosis_rejected',phase=Phase.EXECUTING,feedback_claimed=True,notes=(str(error),'没有下发纠偏，等待原事务恢复'))

    def _receive(self,session,snapshot):
        if hasattr(snapshot,'model_dump'):snapshot=snapshot.model_dump()
        if snapshot['operation_id']!=session.operation_id:return self._save(session,'feedback_wrong_operation',phase=Phase.UNKNOWN)
        if snapshot['status']!='completed':return self._save(session,'feedback_running',phase=Phase.EXECUTING if snapshot['status']=='running' else Phase.UNKNOWN)
        raw=snapshot['result'];expected=self.tools.execution_payload(session.plan,session.observation)
        if not isinstance(raw,dict) or raw.get('payload_hash')!=policy.digest(expected) or raw.get('plan_ref')!=session.plan.ref:
            return self._save(session,'feedback_result_mismatch',phase=Phase.UNKNOWN)
        summary=raw['summary'];restored=summary.get('restoration')=='restored' and summary.get('strict_final') is True
        checks=[]
        if summary.get('outcome')=='passed':
            for req in self.tools.batch(session.requirement):
                rate=summary.get('windows',{}).get('after',{}).get(req['user_slot'],{}).get('mbps')
                checks.append(Check(name=req['user_slot'],expected=f"{req['min_mbps']}–{req['max_mbps']} Mbps",actual=str(rate),
                    passed=type(rate) in (float,int) and req['min_mbps']<=rate<=req['max_mbps']))
            value={'decision':session.diagnosis.model_dump() if session.diagnosis else None,
                'observation':session.feedback_observation.document if session.feedback_observation else None,
                'plan':session.repair_plan.document if session.repair_plan else None}
            checks.append(Check(name='feedback_binding',expected='one unchanged-goal feedback decision',actual=str(summary.get('feedback_action')),
                passed=session.feedback_claimed and session.diagnosis is not None and summary.get('decision_ref')==policy.digest(value)
                    and summary.get('continuous') is True and summary.get('adjustments')==(1 if session.repair_plan else 0)))
        passed=restored and not raw.get('error') and summary.get('outcome')=='passed' and len(checks)==3 and all(c.passed for c in checks)
        result=OperationResult(operation_id=session.operation_id,mode='live',plan_ref=session.plan.ref,
            outcome='succeeded' if passed else 'failed',restoration='restored' if restored else 'failed' if summary.get('restoration')=='failed' else 'unknown',
            checks=tuple(checks),evidence=snapshot['evidence'],detail='F5 测量触发的有限反馈；停止不等于业务成功；'+str(summary.get('feedback_reason',summary.get('error',''))))
        return self._finish(session,result)
