"""F3b: source-checked goals, fresh bound composition and one remote transaction."""
from uuid import uuid4
from ..runtime.compose_contracts import ComposeReply,ComposeSession
from .compose_requirements import assess
from .compose_tools import policy,result
from ..runtime.schemas import Budget,Phase,fingerprint
from ..runtime.workflow import Workflow,CallFailed


class ComposeWorkflow(Workflow):
    def create(self,budget=None):
        budget=budget or Budget(model_calls=4,queries=32,experiments=1,steps=40,tokens=65536,elapsed_seconds=900)
        if budget.experiments!=1:raise ValueError('One composition transaction per session')
        return self.memory.create(ComposeSession(id=uuid4().hex,budget=budget))

    def _run(self,session):
        if session.mode!='real_model_compose':self._stop(session,Phase.FAILED,'Composition session mismatch')
        for attempt in range(2):
            try:
                session,reply=self._call(session,Phase.EXTRACTING,'model_extract_composition','model_calls',
                    lambda:ComposeReply.model_validate(self.provider.extract_composition(session.messages,session.budget.tokens-session.usage.tokens)))
                break
            except CallFailed as failed:
                session=failed.session
                if attempt or session.operation_id or str(failed.__cause__) not in ('invalid_structured_output','incomplete_model_response'):raise
                session=self._save(session,'composition_prewrite_format_retry')
        session=self._save(session,'composition_extracted',requirement=reply.extraction)
        decision,notes=assess(session.requirement,session.messages)
        if decision!='ready':self._stop(session,Phase.WAITING if decision=='clarify' else Phase.REJECTED,*notes)
        try:policy.validate_requests(self.tools.batch(session.requirement))
        except ValueError as error:self._stop(session,Phase.REJECTED,str(error))
        session,observation=self._call(session,Phase.INSPECTING,'inspect_composition','queries',self.tools.inspect_network)
        session=self._save(session,'composition_observation',observation=observation)
        session,plan=self._call(session,Phase.PLANNING,'preview_composition','queries',
            lambda:self.tools.preview_policy(session.requirement,session.requirement_version,observation))
        session,clock=self._call(session,Phase.PLANNING,'read_composition_clock','queries',lambda:self.tools.read_clock(self.now))
        try:
            policy.need(plan.requirement_ref==fingerprint(session.requirement) and plan.requirement_version==session.requirement_version
                and plan.observation_ref==observation.ref and plan.release_id==observation.release_id,'Bound plan mismatch')
            policy.validate(plan.document,self.tools.batch(session.requirement),observation.document,at=clock.observed_at)
        except (ValueError,TypeError,KeyError):self._stop(session,Phase.REJECTED,'Plan differs from goals, source state or validity')
        session=self._save(session,'composition_plan',plan=plan)
        operation_id=uuid4().hex
        try:
            session,snapshot=self._call(session,Phase.EXECUTING,'execute_composition','experiments',
                lambda:self.tools.execute_experiment(operation_id,plan,observation),operation_id=operation_id)
        except CallFailed as failed:return self._reconcile(failed.session)
        return self._receive(session,snapshot)

    def _reconcile(self,session):
        try:session,snapshot=self._call(session,Phase.RECONCILING,'get_composition_result','queries',lambda:self.tools.get_operation_result(session.operation_id))
        except CallFailed as failed:return self._save(failed.session,'composition_unknown',phase=Phase.UNKNOWN,notes=('查询失败，保留原编号，不重放',))
        return self._receive(session,snapshot)

    def _receive(self,session,snapshot):
        if snapshot.operation_id!=session.operation_id:return self._save(session,'composition_mismatch',phase=Phase.UNKNOWN,notes=('返回其他操作，停止写入',))
        if snapshot.status!='completed':return self._save(session,'composition_pending',phase=Phase.EXECUTING if snapshot.status=='running' else Phase.UNKNOWN,
            notes=('查询原操作取得结果；不要重复下发',))
        try:value=result(snapshot,session.plan,session.observation)
        except (ValueError,KeyError,TypeError):return self._save(session,'composition_invalid',phase=Phase.UNKNOWN,notes=('结果证据不完整或绑定不符',))
        return self._finish(session,value)
