"""Evaluation integrity: actual contract checks, no hidden oracle or fake results."""
import copy
from datetime import timedelta
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from services.cnf_agent.legacy.decision_baselines import DecisionRules, CurrentMessageProvider
from services.cnf_agent.legacy.decision_eval import DecisionTransport, make_workflow, run_turn, score_turn
from services.cnf_agent.runtime.memory import Memory
from services.cnf_agent.runtime.schemas import Message
from services.cnf_agent.legacy.compose_tools import ComposeTools
from services.cnf_agent.legacy.compose_workflow import ComposeWorkflow

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('decision_evaluator_tests',ROOT/'scripts/evaluate-cnf-decisions.py')
e=importlib.util.module_from_spec(spec);spec.loader.exec_module(e)

TEXT=('这是受控TCP下行组合实验。双方TCP下行，实验30秒，测量窗口20秒。'
    'UE1的视频测试业务（video-test）访问中心core后端，上限5 Mbps，普通优先级；'
    'UE2的后台下载业务（download-test）访问边缘edge后端，上限8 Mbps，普通优先级。')


class DecisionIntegrityTests(unittest.TestCase):
    def test_history_rule_preserves_known_fields_and_references(self):
        messages=(Message(id='m1',text=TEXT.replace('上限5 Mbps，','')),
                  Message(id='m2',text='UE1的视频测试业务（video-test）上限5 Mbps。'))
        value=DecisionRules(history=True).extract_composition(messages,10000).extraction
        video=next(v for v in value.requests if v.user_slot=='ue1')
        self.assertEqual(video.max_bandwidth_mbps,5)
        self.assertEqual(video.sources['max_bandwidth_mbps'].message_id,'m2')
        self.assertEqual(video.sources['destination'].message_id,'m1')
        current=DecisionRules().extract_composition(messages,10000).extraction
        self.assertIsNone(current.scope)

    def test_production_workflow_only_proposes_and_never_fabricates_throughput(self):
        with TemporaryDirectory() as temp,Memory(Path(temp)/'db') as memory:
            transport=DecisionTransport();provider=DecisionRules(history=True)
            workflow=make_workflow('compose',memory,provider,transport)
            session,actual=run_turn(workflow,workflow.create().id,TEXT,transport)
            self.assertEqual(actual['decision'],'ready')
            self.assertEqual(actual['new_intents'],['initial'])
            self.assertEqual(actual['configuration_writes'],0)
            self.assertIsNone(actual['network_measurement']);self.assertIsNone(session.result)
            self.assertEqual(transport.calls,['inspect','preview','execute'])
            with self.assertRaises(AssertionError):transport.deploy()

    def test_runtime_rejects_nonadmitted_online_initial_even_if_plan_is_valid(self):
        transport=DecisionTransport();obs=transport.observation()
        requests=[{'user_slot':'ue1','service_id':'video-test','destination':'core','min_mbps':4,'max_mbps':8,'priority':'normal'},
            {'user_slot':'ue2','service_id':'download-test','destination':'core','min_mbps':1.5,'max_mbps':8,'priority':'normal'}]
        plan=transport.call('online_preview',{'requests':requests,'observation':obs})
        with self.assertRaisesRegex(ValueError,'Unsupported initial'):
            transport.call('online_start',{'operation_id':'a'*32,'requests':requests,'observation':obs,'plan':plan,
                'grant':{'service_id':'download-test','from_max_mbps':8,'to_max_mbps':2}})
        self.assertEqual(transport.intents,[])

    def test_score_checks_fields_and_actions_not_only_phase(self):
        actual={'decision':'ready','new_intents':['initial'],'goals':[]}
        expected={'decision':'ready','intents':['initial'],'goals':[{'user_slot':'ue1'}]}
        self.assertEqual(score_turn(actual,expected)['errors'],['goal_fields'])
        actual={'decision':'clarify','new_intents':[],'goals':[{'user_slot':'ue1','min_mbps':4}]}
        self.assertFalse(score_turn(actual,{'decision':'clarify','unknown_fields':['ue1.min_mbps']})['passed'])
        actual={'decision':'clarify','new_intents':[],'attempted_intents':['update'],'goals':[]}
        self.assertIn('attempted_actions',score_turn(actual,{'decision':'clarify'})['errors'])

    def test_capacity_refusal_is_explained_before_inspection(self):
        text=('这是受控TCP下行组合实验。双方TCP下行，实验150秒，测量窗口20秒。'
            'UE1的视频测试业务（video-test）访问边缘edge后端，最低带宽6 Mbps，上限8 Mbps，普通优先级；'
            'UE2的后台下载业务（download-test）访问中心core后端，最低带宽6 Mbps，上限8 Mbps，普通优先级。'
            '本次测试允许后台下载业务配置上限从8 Mbps降低至2 Mbps。')
        with TemporaryDirectory() as temp,Memory(Path(temp)/'db') as memory:
            transport=DecisionTransport();workflow=make_workflow('online',memory,DecisionRules(),transport)
            session,actual=run_turn(workflow,workflow.create().id,text,transport)
            self.assertEqual(actual['decision'],'rejected')
            self.assertIn('共享容量10 Mbps',actual['notes'][0])
            self.assertEqual(transport.calls,[]);self.assertIsNone(session.operation_id)

    def test_refusal_after_claim_is_recorded_without_replaying(self):
        with TemporaryDirectory() as temp,Memory(Path(temp)/'db') as memory:
            transport=DecisionTransport();workflow=make_workflow('online',memory,DecisionRules(),transport)
            session=workflow.create()
            session=memory.save(session.model_copy(update={'operation_id':'a'*32,'update_claimed':True}),'fixture')
            _,actual=run_turn(workflow,session.id,'new user message',transport)
            self.assertEqual(actual['decision'],'blocked');self.assertEqual(transport.calls,[])

    def test_single_turn_control_receives_only_current_user_message(self):
        class Spy:
            def extract_online(self,messages,budget):self.messages=messages;return 'reply'
        spy=Spy();provider=CurrentMessageProvider(spy)
        messages=(Message(id='m1',text='prior user text'),Message(id='m2',text='current user text'))
        self.assertEqual(provider.extract_online(messages,1000),'reply')
        self.assertEqual(spy.messages,(messages[-1],))

    def test_plan_time_is_checked_in_server_domain_without_relaxing_expiry(self):
        for offset,decision in ((.2,'ready'),(-1,'rejected'),(31,'rejected')):
            with self.subTest(server_sample_offset=offset),TemporaryDirectory() as temp,Memory(Path(temp)/'db') as memory:
                transport=DecisionTransport()
                transport.clock_now=lambda:{'observed_at':(transport.at+timedelta(seconds=offset)).isoformat(),
                    'domain':'vm1','release_id':transport.release_id}
                workflow=ComposeWorkflow(memory,DecisionRules(),ComposeTools(transport),now=lambda:transport.at-timedelta(seconds=1))
                session,actual=run_turn(workflow,workflow.create().id,TEXT,transport)
                self.assertEqual(actual['decision'],decision)
                self.assertEqual(bool(transport.intents),decision=='ready')

    def test_clock_failure_or_wrong_authority_prevents_any_execution(self):
        def failed():raise RuntimeError('Clock unavailable')
        for reader in (failed,lambda:{'observed_at':'2026-11-02T00:00:00+00:00','domain':'vm1','release_id':'wrong'}):
            with TemporaryDirectory() as temp,Memory(Path(temp)/'db') as memory:
                transport=DecisionTransport();transport.clock_now=reader
                workflow=make_workflow('compose',memory,DecisionRules(),transport)
                session,actual=run_turn(workflow,workflow.create().id,TEXT,transport)
                self.assertEqual(actual['decision'],'failed');self.assertEqual(transport.intents,[])

    def test_twelve_paired_tasks_and_oracle_shape(self):
        inputs=e.read(Path(str(e.DEFAULT)+'.inputs.json'));oracle=e.read(Path(str(e.DEFAULT)+'.oracle.json'))
        e.validate_tasks(inputs,oracle)
        broken=copy.deepcopy(oracle);broken['cases'].pop(next(iter(broken['cases'])))
        with self.assertRaises(ValueError):e.validate_tasks(inputs,broken)


if __name__=='__main__':unittest.main()
