"""F5 wrong-action, stale-evidence, ownership, replay and final-check tests."""
import copy
from datetime import timedelta
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from test_cnf_agent_compose import AT,observation
from services.cnf_agent.feedback_workflow import feedback as q,FeedbackWorkflow,FeedbackTools
from services.cnf_agent.feedback_baselines import FeedbackRules
from services.cnf_agent.feedback_contracts import FeedbackSession,Diagnosis,DiagnosisReply
from services.cnf_agent.memory import Memory
from services.cnf_agent.schemas import Phase,Message,Source
from services.cnf_agent.compose_requirements import assess
from services.cnf_agent.feedback_view import diagnosis_evidence

ROOT=Path(__file__).resolve().parents[1]
item=importlib.util.spec_from_file_location('f5_runtime_test',ROOT/'scripts/cnf-feedback-runtime.py')
runtime=importlib.util.module_from_spec(item);item.loader.exec_module(runtime)
p=q.p


def goals(swap=False):
    return sorted([{'user_slot':'ue2' if swap else 'ue1','service_id':'video-test','destination':'edge','max_mbps':8,'min_mbps':6,'priority':'high'},
        {'user_slot':'ue1' if swap else 'ue2','service_id':'download-test','destination':'core','max_mbps':2,'min_mbps':1.5,'priority':'low'}],key=lambda r:r['user_slot'])


def message(swap=False):
    video,download=('UE2','UE1') if swap else ('UE1','UE2')
    return ('这是受控TCP下行组合实验。双方TCP下行，连续实验150秒，测量窗口20秒。'
        +video+'的视频测试业务（video-test）访问边缘edge后端，最低带宽6 Mbps，上限8 Mbps，高优先级；'
        +download+'的后台下载测试业务（download-test）访问中心core后端，最低带宽1.5 Mbps，上限2 Mbps，低优先级。'
        +q.AUTHORIZATION+'。')


def sample(slot,seconds,count):
    host='10.60.0.'+('1' if slot=='ue1' else '2');port=p.spec()['ingress'][slot]['nodePort']
    raw=f'14 12345\nESTAB 0 0 {host}:45000 192.168.244.128:{port} users:(("iperf3",pid=14,fd=5)) ino:123 bytes_received:{count}\n'
    return {**q.parse_receiver(raw,host,port),'raw':raw,'query_seconds':.1,'monotonic':float(seconds),'observed_at':(AT+timedelta(seconds=seconds)).isoformat()}


def evidence(requests=None,fault=False,missing=False):
    requests=requests or goals();doc=observation()
    doc['bindings']={slot:{'ip':'10.60.0.'+str(i),'session_id':'s'+str(i)} for i,slot in enumerate(('ue1','ue2'),1)}
    telemetry={}
    for req in requests:
        rate=1.9 if req['service_id']=='download-test' or fault else 7.6
        a=sample(req['user_slot'],5,100000);b=sample(req['user_slot'],25,100000+round(rate*1e6/8*20))
        telemetry[req['user_slot']]=q.evidence_window(a,b)
    doc.update(observed_at=(AT+timedelta(seconds=26)).isoformat(),expires_at=(AT+timedelta(seconds=55)).isoformat(),
        decision_deadline=(AT+timedelta(seconds=90)).isoformat(),feedback_operation_id='a'*32,
        configuration=q.fault_queues(requests) if fault else p.queues(requests,True),owned_configuration=True,
        telemetry_status='insufficient' if missing else 'complete',telemetry={} if missing else telemetry)
    return doc


def diagnosis(doc,requests=None):
    return FeedbackRules().diagnose_feedback(requests or goals(),{'ref':p.digest(doc),'document':doc},65536).diagnosis


class FeedbackPolicyTests(unittest.TestCase):
    def test_classification_tracks_service_after_role_swap(self):
        for swap in (False,True):
            req=goals(swap)
            for fault,missing,expected in ((False,False,('maintain','goals_met')),(True,False,('repair','owned_config_mismatch')),
                (False,True,('stop','insufficient_evidence'))):
                doc=evidence(req,fault,missing);self.assertEqual(q.classify(req,doc),expected)
                q.validate_decision(diagnosis(doc,req).model_dump(),req,doc,'a'*32,at=AT+timedelta(seconds=27))

    def test_existing_sources_and_authorization_are_explicit(self):
        for swap in (False,True):
            messages=(Message(id='m1',text=message(swap)),)
            extraction=FeedbackRules().extract_feedback(messages,65536).extraction
            self.assertEqual(assess(extraction,messages,online=True),('ready',()))
            self.assertEqual(FeedbackTools.batch(extraction),goals(swap))
            self.assertEqual(extraction.feedback_source.quote,q.AUTHORIZATION)

    def test_no_unsupported_or_lowered_goals(self):
        for key,value in (('min_mbps',4),('max_mbps',5),('destination','core'),('priority','normal')):
            req=goals();req[0][key]=value
            with self.assertRaises(ValueError):q.validate_goals(req)

    def test_raw_counts_socket_and_window_cannot_be_fabricated(self):
        for mutation in ('count','socket','pid','duration','nan','missing_raw','slow','stale'):
            doc=evidence(fault=True);v=doc['telemetry']['ue1']
            if mutation=='count':v['last']['bytes_received']+=1
            if mutation=='socket':v['last']['socket']['inode']='456'
            if mutation=='pid':v['last']['pid_marker']='15 12345'
            if mutation=='duration':v['last']['monotonic']=5.5
            if mutation=='nan':v['last']['monotonic']=float('nan')
            if mutation=='missing_raw':v['last']['raw']=''
            if mutation=='slow':v['last']['query_seconds']=5
            if mutation=='stale':doc['observed_at']=(AT+timedelta(seconds=60)).isoformat()
            self.assertEqual(q.classify(goals(),doc),('stop','insufficient_evidence'),mutation)

    def test_correct_configuration_and_low_measurement_does_not_prove_a_cause(self):
        doc=evidence(fault=True);doc['configuration']=p.queues(goals(),True)
        self.assertEqual(q.classify(goals(),doc),('stop','unknown_cause'))
        doc=evidence(fault=True);doc['owned_configuration']=False
        self.assertEqual(q.classify(goals(),doc),('stop','unknown_cause'))

    def test_bounded_model_view_preserves_decision_evidence_without_resource_inventory(self):
        for fault,missing in ((False,False),(True,False),(False,True)):
            doc=evidence(fault=fault,missing=missing);doc['protected']={'private_inventory':'x'*90000}
            view=diagnosis_evidence(doc)
            self.assertLess(len(json.dumps(view).encode()),16000)
            self.assertNotIn('protected',view);self.assertNotIn('fixture_ref',view)
            self.assertEqual(q.classify(goals(),view),q.classify(goals(),doc))
            view['bindings']['ue1']['ip']='changed'
            self.assertEqual(doc['bindings']['ue1']['ip'],'10.60.0.1')

    def test_forged_action_expiry_operation_and_evidence_are_rejected(self):
        doc=evidence();value=diagnosis(doc).model_dump()
        for key,wrong in (('action','repair'),('reason','unknown_cause'),('observation_ref','wrong'),('evidence_refs',['configuration']),
            ('evidence_refs',['telemetry; rm']),('explanation','')):
            changed=copy.deepcopy(value);changed[key]=wrong
            with self.assertRaises(ValueError):q.validate_decision(changed,goals(),doc,'a'*32,at=AT+timedelta(seconds=27))
        for at,op in ((AT+timedelta(seconds=56),'a'*32),(AT,'a'*32),(AT+timedelta(seconds=27),'b'*32)):
            with self.assertRaises(ValueError):q.validate_decision(value,goals(),doc,op,at=at)

    def test_socket_parser_rejects_duplicates_control_socket_and_wrong_process(self):
        raw=sample('ue1',5,100000)['raw']
        for changed in (raw+raw.splitlines()[1]+'\n',raw.replace('pid=14','pid=15'),raw.replace('bytes_received:100000','bytes_received:4')):
            with self.assertRaises(ValueError):q.parse_receiver(changed,'10.60.0.1',31601)

    def test_remote_single_claim_and_forged_observation(self):
        doc=evidence(fault=True);value=diagnosis(doc).model_dump();at=AT+timedelta(seconds=27)
        plan=p.plan(goals(),doc,shared=True,at=at)
        with TemporaryDirectory() as temp,patch.object(p,'now',return_value=at),patch.object(runtime.p,'now',return_value=at),patch.object(runtime.q.p,'now',return_value=at):
            folder=Path(temp);(folder/'issued').mkdir()
            (folder/'issued'/(p.digest(doc)+'.json')).write_text(json.dumps(doc))
            (folder/'receipt.json').write_text(json.dumps({'payload':{'mode':'feedback','observation':doc,'requests':goals()}}))
            first=runtime.submit(folder,'a'*32,value,doc,plan)
            self.assertEqual(runtime.submit(folder,'a'*32,value,doc,plan),first)
            changed=copy.deepcopy(value);changed['explanation']='Another decision'
            with self.assertRaises(ValueError):runtime.submit(folder,'a'*32,changed,doc,plan)
            altered=copy.deepcopy(doc);altered['bindings']['ue1']['session_id']='other'
            with self.assertRaises(ValueError):runtime.submit(folder,'a'*32,value,altered,plan)


class FeedbackTransport:
    release_id='a'*64
    def __init__(self,fault=False,missing=False):
        self.calls=[];self.at=AT;self.ready=False;self.finished=False;self.fault=fault;self.missing=missing;self.lost=False
        self.obs=observation();self.obs['bindings']=evidence()['bindings']
    def call(self,command,args):
        self.calls.append(command)
        if command=='inspect':return self.obs
        if command=='online_preview':return p.plan(args['requests'],args['observation'],shared=True,at=self.at)
        if command=='feedback_start':
            self.op=args['operation_id'];self.payload={'mode':'feedback',**{k:v for k,v in args.items() if k!='operation_id'}}
        if command=='feedback_observe':
            if not self.ready:return {'status':'sampling'}
            doc=evidence(fault=self.fault,missing=self.missing);doc['feedback_operation_id']=self.op
            return {'status':'ready','observation':doc}
        if command=='feedback_submit':
            self.decision={k:v for k,v in args.items() if k!='operation_id'}
            if self.lost:raise RuntimeError('Lost acknowledgement')
            return {'operation_id':self.op,'decision_ref':p.digest(self.decision),'status':'accepted'}
        result=None
        if self.finished:
            decision=getattr(self,'decision',None);action=decision['decision']['action'] if decision else None
            summary={'outcome':'stopped' if action=='stop' else 'passed' if decision else 'failed','restoration':'restored','strict_final':True,
                'plan_ref':self.payload['plan']['plan_ref'],'continuous':True,'adjustments':int(action=='repair'),
                'decision_ref':p.digest(decision) if decision else None,'feedback_action':action,
                'windows':{'after':{'ue1':{'mbps':7.6},'ue2':{'mbps':1.9}}}}
            result={'payload_hash':p.digest(self.payload),'plan_ref':self.payload['plan']['plan_ref'],'summary':summary,'error':None}
        return {'operation_id':self.op,'status':'completed' if self.finished else 'running','result':result,'evidence':'fixture'}


class FeedbackWorkflowTests(unittest.TestCase):
    def run_flow(self,fault=False,missing=False,lost=False,provider=None):
        temp=TemporaryDirectory();self.addCleanup(temp.cleanup);memory=Memory(Path(temp.name)/'state.sqlite');self.addCleanup(memory.close)
        transport=FeedbackTransport(fault,missing);transport.lost=lost
        workflow=FeedbackWorkflow(memory,provider or FeedbackRules(),FeedbackTools(transport),now=lambda:transport.at)
        session=workflow.advance(workflow.create().id,message());self.assertEqual(session.phase,Phase.EXECUTING)
        self.assertIsNone(workflow.advance(session.id).diagnosis)
        transport.ready=True;transport.at=AT+timedelta(seconds=27)
        state=workflow.advance(session.id)
        return workflow,transport,state

    def test_measurement_triggers_once_without_second_user_message(self):
        for fault in (False,True):
            workflow,t,s=self.run_flow(fault)
            self.assertEqual(len(s.messages),1);self.assertEqual(s.requirement_version,1)
            self.assertEqual(s.diagnosis.action,'repair' if fault else 'maintain')
            self.assertEqual(bool(s.repair_plan),fault)
            t.finished=True;done=workflow.advance(s.id)
            self.assertEqual(done.phase,Phase.SUCCEEDED)
            self.assertEqual(t.calls.count('feedback_submit'),1);self.assertEqual(t.calls.count('feedback_start'),1)
            self.assertEqual(workflow.advance(s.id),done)
            with self.assertRaises(ValueError):workflow.advance(s.id,'change goals')

    def test_insufficient_evidence_stops_and_is_not_business_success(self):
        workflow,t,s=self.run_flow(missing=True)
        self.assertEqual(s.diagnosis.action,'stop');self.assertIsNone(s.repair_plan)
        t.finished=True;done=workflow.advance(s.id)
        self.assertEqual(done.phase,Phase.FAILED);self.assertEqual(done.result.restoration,'restored')

    def test_lost_reply_is_reconciled_without_replaying_model_or_adjustment(self):
        workflow,t,s=self.run_flow(fault=True,lost=True)
        self.assertEqual(s.phase,Phase.UNKNOWN);self.assertTrue(s.feedback_claimed)
        before=s.usage.model_calls;workflow.provider=None
        workflow.advance(s.id);t.finished=True;done=workflow.advance(s.id)
        self.assertEqual(done.phase,Phase.SUCCEEDED);self.assertEqual(done.usage.model_calls,before)
        self.assertEqual(t.calls.count('feedback_submit'),1)

    def test_wrong_model_diagnosis_never_reaches_actuator(self):
        class Bad(FeedbackRules):
            def diagnose_feedback(self,*args):
                value=super().diagnose_feedback(*args)
                return value.model_copy(update={'diagnosis':value.diagnosis.model_copy(update={'action':'repair'})})
        workflow,t,s=self.run_flow(provider=Bad())
        self.assertNotIn('feedback_submit',t.calls);self.assertIsNone(s.repair_plan)
        self.assertTrue(s.feedback_claimed)
        t.finished=True;self.assertEqual(workflow.advance(s.id).phase,Phase.FAILED)

    def test_missing_or_forged_authorization_prevents_any_network_call(self):
        with TemporaryDirectory() as temp,Memory(Path(temp)/'db') as memory:
            t=FeedbackTransport();w=FeedbackWorkflow(memory,FeedbackRules(),FeedbackTools(t))
            state=w.advance(w.create().id,message().replace(q.AUTHORIZATION,''))
            self.assertEqual(state.phase,Phase.REJECTED);self.assertFalse(t.calls)

    def test_prewrite_inspection_can_recheck_once_but_never_starts_on_failure(self):
        for failures in (1,2):
            class Flaky(FeedbackTransport):
                def __init__(self):super().__init__();self.failures=failures
                def call(self,command,args):
                    if command=='inspect' and self.failures:
                        self.calls.append(command);self.failures-=1;raise RuntimeError('Read-only transport unavailable')
                    return super().call(command,args)
            with TemporaryDirectory() as temp,Memory(Path(temp)/'db') as memory:
                t=Flaky();w=FeedbackWorkflow(memory,FeedbackRules(),FeedbackTools(t),now=lambda:t.at)
                state=w.advance(w.create().id,message())
                self.assertEqual(t.calls.count('inspect'),2)
                self.assertEqual(t.calls.count('feedback_start'),1 if failures==1 else 0)
                self.assertEqual(state.phase,Phase.EXECUTING if failures==1 else Phase.FAILED)

    def test_prewrite_format_retry_is_bounded_and_all_failed_tokens_count(self):
        from services.cnf_agent.provider import ProviderCallError
        for failures in (1,2):
            class Flaky(FeedbackRules):
                def __init__(self):self.left=failures
                def extract_feedback(self,*args):
                    if self.left:
                        self.left-=1;raise ProviderCallError('invalid_structured_output',31,{'provider':'test'})
                    return super().extract_feedback(*args)
            with TemporaryDirectory() as temp,Memory(Path(temp)/'db') as memory:
                t=FeedbackTransport();w=FeedbackWorkflow(memory,Flaky(),FeedbackTools(t),now=lambda:t.at)
                state=w.advance(w.create().id,message())
                self.assertEqual(state.usage.model_calls,2);self.assertEqual(state.usage.tokens,31*failures)
                self.assertEqual(t.calls.count('feedback_start'),1 if failures==1 else 0)

    def test_receiver_reader_verifies_current_process_start_time_before_counters(self):
        from types import SimpleNamespace
        raw=sample('ue1',5,100000)['raw'];binding={'pod':'ue','ip':'10.60.0.1'}
        with patch.object(runtime.r.m1,'kube',return_value=SimpleNamespace(stdout=raw)) as call:
            runtime.receiver_sample(binding,'ue1','a'*32)
            script=call.call_args.args[-1]
            self.assertIn('/proc/$p/stat',script);self.assertIn('[ "$s" = "$t" ] || exit 3',script)


if __name__=='__main__':unittest.main()
