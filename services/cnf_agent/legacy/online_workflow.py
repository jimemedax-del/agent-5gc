"""Real model, fresh observations and one CAS-claimed online adjustment."""
from datetime import datetime
import re
from uuid import uuid4
from .compose_requirements import assess
from .compose_tools import policy,ComposeTools
from ..runtime.online_contracts import OnlineReply,OnlineSession,OnlineReceipt
from ..runtime.live_contracts import OperationSnapshot
from ..runtime.compose_contracts import ComposeObservation,ComposePlan
from ..runtime.schemas import Budget,Message,Phase,Check,OperationResult,fingerprint
from ..runtime.workflow import Workflow,CallFailed,StopRun

GRANT={'service_id':'download-test','from_max_mbps':8,'to_max_mbps':2}


class OnlineTools(ComposeTools):
    def preview_policy(self,requirement,version,observation):
        document=self.transport.call('online_preview',{'requests':self.batch(requirement),'observation':observation.document})
        return ComposePlan(ref=document['plan_ref'],requirement_ref=fingerprint(requirement),requirement_version=version,
            observation_ref=observation.ref,expires_at=datetime.fromisoformat(document['expires_at']),release_id=observation.release_id,document=document)

    def execute_experiment(self,operation_id,plan,observation):
        return OperationSnapshot.model_validate(self.transport.call('online_start',{'operation_id':operation_id,'requests':plan.document['requests'],
            'observation':observation.document,'plan':plan.document,'mode':'online','grant':GRANT}))

    def observe_active(self,operation_id):
        value=self.transport.call('online_observe',{'operation_id':operation_id})
        return ComposeObservation(ref=policy.digest(value),observed_at=datetime.fromisoformat(value['observed_at']),
            expires_at=datetime.fromisoformat(value['expires_at']),release_id=self.transport.release_id,document=value)

    def update(self,operation_id,plan,observation):
        return OnlineReceipt.model_validate(self.transport.call('online_update',{'operation_id':operation_id,'requests':plan.document['requests'],
            'observation':observation.document,'plan':plan.document}))


def permission(requirement,messages):
    source=requirement.concession_source;texts={m.id:m.text for m in messages}
    return bool(source and source.message_id in texts and source.quote in texts[source.message_id]
        and re.search(r'允许.*(?:下载|download-test).*8\s*Mbps.*2\s*Mbps',source.quote,re.I))


class OnlineWorkflow(Workflow):
    def create(self,budget=None):
        budget=budget or Budget(model_calls=4,queries=32,experiments=1,steps=40,tokens=65536,elapsed_seconds=900)
        if budget.experiments!=1:raise ValueError('One shared transaction')
        return self.memory.create(OnlineSession(id=uuid4().hex,budget=budget))

    def advance(self,session_id,text=None):
        session=self.memory.load(session_id)
        if session.operation_id and session.result is None:
            if text is not None:return self.change(session_id,text)
            try:return self._reconcile(session)
            except StopRun as stopped:return stopped.session
        return super().advance(session_id,text)

    def _extract_goals(self,session):
        for attempt in range(2):
            try:
                session,reply=self._call(session,Phase.EXTRACTING,'model_extract_online','model_calls',
                    lambda:OnlineReply.model_validate(self.provider.extract_online(session.messages,session.budget.tokens-session.usage.tokens)))
                break
            except CallFailed as failed:
                session=failed.session
                if attempt or session.update_claimed or str(failed.__cause__) not in ('invalid_structured_output','incomplete_model_response'):raise
                session=self._save(session,'online_prewrite_format_retry')
        session=self._save(session,'online_goals',requirement=reply.extraction)
        decision,notes=assess(session.requirement,session.messages,online=True)
        if decision!='ready':self._stop(session,Phase.WAITING if decision=='clarify' else Phase.REJECTED,*notes)
        if not permission(session.requirement,session.messages):self._stop(session,Phase.REJECTED,'本次下载让步授权缺失或来源无效')
        try:
            requests=policy.validate_requests(self.tools.batch(session.requirement),shared=True)
            policy.queues(requests,True)
        except ValueError as error:
            detail=str(error)
            if detail=='Insufficient shared capacity':
                limits=policy.spec()['roundTwo']
                detail=(f"最低带宽目标合计{sum(r['min_mbps'] for r in requests):g} Mbps，"
                    f"加{limits['admissionMarginMbps']:g} Mbps准入余量超过共享容量{limits['capacityMbps']:g} Mbps；未执行")
            self._stop(session,Phase.REJECTED,detail)
        return session

    def _bound(self,session,plan,obs,at):
        policy.need(plan.requirement_ref==fingerprint(session.requirement) and plan.requirement_version==session.requirement_version
            and plan.observation_ref==obs.ref and plan.release_id==obs.release_id,'Plan binding differs')
        policy.validate(plan.document,self.tools.batch(session.requirement),obs.document,shared=True,at=at)

    def _run(self,session):
        if session.mode!='real_model_online':self._stop(session,Phase.FAILED,'Online mode mismatch')
        session=self._extract_goals(session)
        for attempt in range(2):
            try:
                session,obs=self._call(session,Phase.INSPECTING,'inspect_shared','queries',self.tools.inspect_network)
                break
            except CallFailed as failed:
                session=failed.session
                if attempt or session.operation_id or not any(v in str(failed.__cause__) for v in ('Strict 5GC verify failed','UE tunnel ping failed')):raise
                session=self._save(session,'online_prewrite_readiness_recheck')
        session=self._save(session,'online_initial_observation',observation=obs,initial_requirement=session.requirement)
        session,plan=self._call(session,Phase.PLANNING,'preview_shared','queries',lambda:self.tools.preview_policy(session.requirement,session.requirement_version,obs))
        session,clock=self._call(session,Phase.PLANNING,'read_shared_clock','queries',lambda:self.tools.read_clock(self.now))
        try:self._bound(session,plan,obs,clock.observed_at)
        except (ValueError,TypeError,KeyError):self._stop(session,Phase.REJECTED,'Shared plan does not match current goals/state')
        session=self._save(session,'online_initial_plan',plan=plan)
        op=uuid4().hex
        try:session,snap=self._call(session,Phase.EXECUTING,'start_shared','experiments',lambda:self.tools.execute_experiment(op,plan,obs),operation_id=op)
        except CallFailed as failed:return self._reconcile(failed.session)
        return self._receive(session,snap)

    def change(self,session_id,text):
        session=self.memory.load(session_id)
        if session.mode!='real_model_online' or not session.operation_id or session.result is not None or session.update_claimed:
            raise ValueError('No pending bounded online adjustment')
        session=self._save(session,'online_change_message',messages=(*session.messages,Message(id='m'+str(len(session.messages)+1),text=text)),
            requirement_version=session.requirement_version+1,notes=())
        try:
            session=self._extract_goals(session)
            session,obs=self._call(session,Phase.INSPECTING,'observe_active','queries',lambda:self.tools.observe_active(session.operation_id))
            session=self._save(session,'online_change_observation',update_observation=obs)
            policy.need(obs.document['bindings']==session.observation.document['bindings'] and obs.document['fixture_ref']==session.observation.document['fixture_ref'],'Session/fixture changed')
            session,plan=self._call(session,Phase.PLANNING,'preview_change','queries',lambda:self.tools.preview_policy(session.requirement,session.requirement_version,obs))
            session,clock=self._call(session,Phase.PLANNING,'read_shared_clock','queries',lambda:self.tools.read_clock(self.now))
            self._bound(session,plan,obs,clock.observed_at)
            session=self._save(session,'online_change_claimed',update_claimed=True,update_plan=plan)
            # Claim is durable before the RPC; lost replies only query the original run.
            try:
                session,receipt=self._call(session,Phase.EXECUTING,'update_shared','queries',lambda:self.tools.update(session.operation_id,plan,obs))
                receipt=receipt.model_dump()
                expected={'requests':plan.document['requests'],'observation':obs.document,'plan':plan.document}
                policy.need(receipt['operation_id']==session.operation_id and receipt['update_ref']==policy.digest(expected),'Update receipt mismatch')
                return self._save(session,'online_change_receipt',phase=Phase.EXECUTING,update_receipt=receipt)
            except CallFailed as failed:return self._save(failed.session,'online_change_unknown',phase=Phase.UNKNOWN,notes=('调整回复丢失；只查询原事务，不重放',))
        except StopRun as stopped:return stopped.session
        except CallFailed as failed:return self._save(failed.session,'online_change_failed',phase=Phase.EXECUTING,notes=('调整失败，等待远端收尾',))
        except (ValueError,TypeError,KeyError) as error:return self._save(session,'online_change_rejected',phase=Phase.EXECUTING,notes=(str(error),))

    def _reconcile(self,session):
        try:session,snapshot=self._call(session,Phase.RECONCILING,'get_shared_result','queries',lambda:self.tools.get_operation_result(session.operation_id))
        except CallFailed as failed:return self._save(failed.session,'online_unknown',phase=Phase.UNKNOWN)
        return self._receive(session,snapshot.model_dump() if hasattr(snapshot,'model_dump') else snapshot)

    def _receive(self,session,snapshot):
        try:return self._checked_result(session,snapshot)
        except (ValueError,KeyError,TypeError,AttributeError):return self._save(session,'online_invalid_evidence',phase=Phase.UNKNOWN,notes=('结果证据不足，查询原操作，禁止重放',))

    def _checked_result(self,session,snapshot):
        if hasattr(snapshot,'model_dump'):snapshot=snapshot.model_dump()
        if snapshot['operation_id']!=session.operation_id:return self._save(session,'online_wrong_operation',phase=Phase.UNKNOWN)
        if snapshot['status']!='completed':return self._save(session,'online_pending',phase=Phase.EXECUTING if snapshot['status']=='running' else Phase.UNKNOWN)
        raw=snapshot['result'];expected={'requests':session.plan.document['requests'],'observation':session.observation.document,
            'plan':session.plan.document,'mode':'online','grant':GRANT}
        if raw.get('payload_hash')!=policy.digest(expected) or raw.get('plan_ref')!=session.plan.ref:
            return self._save(session,'online_invalid_result',phase=Phase.UNKNOWN)
        s=raw['summary'];restored=s.get('restoration')=='restored' and s.get('strict_final') is True;checks=[]
        if s.get('outcome')=='passed' and session.update_plan is not None:
            for stage,demands in (('initial',session.initial_requirement),('updated',session.requirement)):
                windows=s.get('windows',{}).get(stage,{})
                for demand in demands.requests:
                    v=windows.get(demand.user_slot,{}).get('mbps')
                    passed=type(v) in (float,int) and demand.min_bandwidth_mbps<=v<=demand.max_bandwidth_mbps
                    checks.append(Check(name=stage+'/'+demand.user_slot,expected=f'{demand.min_bandwidth_mbps}–{demand.max_bandwidth_mbps}',actual=str(v),passed=passed))
                checks.append(Check(name=stage+'/aggregate',expected='≤10.2 Mbps',actual=str(sum(v['mbps'] for v in windows.values())),
                    passed=len(windows)==2 and sum(v['mbps'] for v in windows.values())<=10.2))
            checks.append(Check(name='online_binding',expected='one bounded same-flow update',actual=str(s.get('update',{})),passed=
                s.get('continuous') is True and s.get('adjustments')==1 and s['update']['plan_ref']==session.update_plan.ref
                and 0<=s['update']['response_seconds']<=60))
        passed=restored and not raw.get('error') and s.get('outcome')=='passed' and len(checks)==7 and all(c.passed for c in checks)
        value=OperationResult(operation_id=session.operation_id,mode='live',plan_ref=session.plan.ref,
            outcome='succeeded' if passed else 'failed',restoration='restored' if restored else ('failed' if s.get('restoration')=='failed' else 'unknown'),
            checks=tuple(checks),evidence=snapshot['evidence'],detail='F4 同一TCP会话一次在线调整；合成窗口目标，不是原生5G QoS；'+str(s.get('error','')))
        return self._finish(session,value)
