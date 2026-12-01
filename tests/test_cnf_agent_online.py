"""F4 expiry, concession, role symmetry and single adjustment boundaries."""
import copy
from datetime import timedelta
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from test_cnf_agent_compose import AT,observation
from services.cnf_agent.runtime.online_contracts import OnlineExtraction,OnlineSession
from services.cnf_agent.legacy.online_workflow import permission,OnlineWorkflow,OnlineTools,GRANT
from services.cnf_agent.runtime.memory import Memory
from services.cnf_agent.runtime.schemas import Message,Source,Phase
from services.cnf_agent.legacy.online_baselines import RuleProvider
from services.cnf_agent.legacy.compose_requirements import assess

ROOT=Path(__file__).resolve().parents[1]
item=importlib.util.spec_from_file_location('online_evaluation_tests',ROOT/'scripts/evaluate-cnf-online.py')
e=importlib.util.module_from_spec(item);item.loader.exec_module(e)
item=importlib.util.spec_from_file_location('online_runtime_tests',ROOT/'scripts/cnf-compose-online.py')
o=importlib.util.module_from_spec(item);item.loader.exec_module(o)
p=o.p


def live():return {**observation(),'observed_at':AT.isoformat(),'expires_at':(AT+timedelta(seconds=15)).isoformat(),
    'online_operation_id':'a'*32,'elapsed_seconds':35,'event_deadline':(AT+timedelta(seconds=55)).isoformat()}


class OnlineTests(unittest.TestCase):
    def test_sustained_control_connection_timeout_is_prepared_and_restored_separately(self):
        default=json.loads(o.f.lds({'ue1':'edge','ue2':'core'}))
        sustained=json.loads(o.f.lds({'ue1':'edge','ue2':'core'},idle_timeout_seconds=300))
        for value,timeout in ((default,'60s'),(sustained,'300s')):
            self.assertTrue(all(v['filter_chains'][0]['filters'][0]['typed_config']['idle_timeout']==timeout for v in value['resources']))
        with self.assertRaises(ValueError):o.f.listener('ue1','edge',idle_timeout_seconds=0)

    def test_receiver_scheduler_jitter_uses_actual_contiguous_bytes_without_imputation(self):
        data={'start':{'test_start':{'reverse':1}},'intervals':[{'sum':{'start':i+.063,'end':i+1+.063,'seconds':1,
            'bytes':237500,'sender':False}} for i in range(150)]}
        with self.assertRaises(ValueError):o.r.receive_window(data,42,62)
        value=o.r.receive_window(data,42,62,boundary_tolerance=.2)
        self.assertEqual(value['mbps'],1.9);self.assertEqual(value['actual_start'],42.063)
        self.assertEqual(value['actual_end'],62.063);self.assertEqual(value['seconds'],20)
        broken=copy.deepcopy(data);del broken['intervals'][50]
        with self.assertRaises(ValueError):o.r.receive_window(broken,42,62,boundary_tolerance=.2)

    def test_rule_control_reads_numbers_and_roles_without_experiment_id_lookup(self):
        for swap in (False,True):
            for changed in (False,True):
                messages=(Message(id='m1',text=e.message(swap,changed)),)
                reply=RuleProvider().extract_online(messages,65536)
                self.assertEqual(assess(reply.extraction,messages,online=True),('ready',()))
                self.assertEqual(OnlineTools.batch(reply.extraction),e.targets(swap,changed))
                self.assertTrue(permission(reply.extraction,messages))
        message=Message(id='m1',text=e.message().replace('最低带宽4 Mbps，',''))
        self.assertEqual(assess(RuleProvider().extract_online((message,),65536).extraction,(message,),online=True)[0],'clarify')

    def test_same_constraints_follow_service_role_after_ue_swap(self):
        for swap in (False,True):
            initial=e.targets(swap);changed=e.targets(swap,True);obs=live();plan=p.plan(changed,obs,shared=True,at=AT)
            o.validate_initial(initial,GRANT)
            o.validate_update(changed,obs,plan,initial,GRANT,'a'*32,at=AT)
            self.assertEqual(plan['queues']['classes']['ue2' if swap else 'ue1']['rate'],6)

    def test_priority_minimum_capacity_and_binding_are_not_optional(self):
        for field,value in [('priority','low'),('min_mbps',None),('max_mbps',5),('user_slot','ue3')]:
            changed=e.targets(changed=True);changed[0][field]=value
            with self.assertRaises(ValueError):p.plan(changed,live(),shared=True,at=AT)
        changed=e.targets(changed=True);changed[1].update(min_mbps=6,max_mbps=8)
        with self.assertRaises(ValueError):p.plan(changed,live(),shared=True,at=AT)

    def test_expired_foreign_observation_and_unauthorized_concession_rejected(self):
        obs=live();req=e.targets(changed=True);plan=p.plan(req,obs,shared=True,at=AT)
        with self.assertRaises(ValueError):o.validate_update(req,obs,plan,e.targets(),GRANT,'b'*32,at=AT)
        with self.assertRaises(ValueError):o.validate_update(req,obs,plan,e.targets(),{},'a'*32,at=AT)
        with self.assertRaises(ValueError):o.validate_update(req,obs,plan,e.targets(),GRANT,'a'*32,at=AT+timedelta(seconds=16))
        wrong=copy.deepcopy(req);wrong[0]['destination']='core';new=p.plan(wrong,obs,shared=True,at=AT)
        with self.assertRaises(ValueError):o.validate_update(wrong,obs,new,e.targets(),GRANT,'a'*32,at=AT)

    def test_permissions_require_exact_user_quote_and_bounded_rates(self):
        message=Message(id='m1',text='本次实验允许后台下载业务配置上限从8 Mbps降低至2 Mbps。')
        extraction=OnlineExtraction(concession_source=Source(message_id='m1',quote=message.text))
        self.assertTrue(permission(extraction,(message,)))
        self.assertFalse(permission(extraction,()))
        self.assertFalse(permission(OnlineExtraction(),(message,)))

    def test_update_is_atomically_claimed_and_exact_requery_is_idempotent(self):
        obs=live();req=e.targets(changed=True);plan=p.plan(req,obs,shared=True,at=AT)
        with TemporaryDirectory() as temp,patch.object(p,'now',return_value=AT):
            folder=Path(temp);(folder/'issued').mkdir()
            (folder/'issued'/(p.digest(obs)+'.json')).write_text(json.dumps(obs))
            (folder/'receipt.json').write_text(json.dumps({'payload':{'mode':'online','observation':observation(),'requests':e.targets(),'grant':GRANT}}))
            first=o.submit(folder,'a'*32,req,obs,plan)
            self.assertEqual(o.submit(folder,'a'*32,req,obs,plan),first)
            wrong=copy.deepcopy(obs);wrong['bindings']['ue1']['session_id']='other'
            other=p.plan(req,wrong,shared=True,at=AT)
            with self.assertRaises(ValueError):o.submit(folder,'a'*32,req,wrong,other)
            self.assertEqual(json.loads((folder/'online-update.json').read_text())['plan'],plan)

    def test_persisted_claim_blocks_second_update_before_any_model_or_tool_call(self):
        with TemporaryDirectory() as temp,Memory(Path(temp)/'state.sqlite') as memory:
            state=memory.create(OnlineSession(id='session',operation_id='a'*32,update_claimed=True))
            workflow=OnlineWorkflow(memory,None,None)
            with self.assertRaises(ValueError):workflow.change(state.id,'repeat')
            self.assertTrue(memory.load(state.id).update_claimed)

    def test_lost_client_update_does_not_remove_root_or_restart_streams(self):
        lines=o.r.tc_commands(p.plan(e.targets(changed=True),live(),shared=True,at=AT)['queues'],update=True)
        self.assertEqual(len(lines),2)
        self.assertTrue(all(line.startswith('class change ') for line in lines))
        with self.assertRaises(ValueError):o.r.stop_client({},'../bad',True)


class OnlineTransport:
    release_id='a'*64
    def __init__(self):self.at=AT;self.calls=[];self.finished=False;self.lost=False;self.inspect_failures=0
    def call(self,command,args):
        self.calls.append(command)
        if command=='inspect':
            if self.inspect_failures:
                self.inspect_failures-=1;raise RuntimeError('Strict 5GC verify failed')
            return observation()
        if command=='online_preview':return p.plan(args['requests'],args['observation'],shared=True,at=self.at)
        if command=='online_start':
            self.payload={k:v for k,v in args.items() if k!='operation_id'};self.op=args['operation_id']
        if command=='online_observe':return {**observation(),'observed_at':self.at.isoformat(),'expires_at':(self.at+timedelta(seconds=15)).isoformat(),
            'online_operation_id':self.op,'elapsed_seconds':35,'event_deadline':(self.at+timedelta(seconds=55)).isoformat()}
        if command=='online_update':
            self.update=args
            if self.lost:raise RuntimeError('Lost update reply')
            return {'operation_id':self.op,'status':'accepted','update_ref':p.digest({k:v for k,v in args.items() if k!='operation_id'})}
        result=None
        if self.finished:
            changed=getattr(self,'update',None)
            summary={'outcome':'passed' if changed else 'failed','restoration':'restored','strict_final':True,'plan_ref':self.payload['plan']['plan_ref'],
                'continuous':bool(changed),'adjustments':int(bool(changed)),
                'windows':{'initial':{'ue1':{'mbps':4.7},'ue2':{'mbps':4.7}},'updated':{'ue1':{'mbps':7.6},'ue2':{'mbps':1.9}}},
                'update':{'plan_ref':changed['plan']['plan_ref'] if changed else None,'response_seconds':8}}
            result={'payload_hash':p.digest(self.payload),'plan_ref':self.payload['plan']['plan_ref'],'summary':summary,'error':None}
        return {'operation_id':self.op,'status':'completed' if self.finished else 'running','result':result,'evidence':'fixture'}


class OnlineWorkflowTests(unittest.TestCase):
    def test_readiness_may_recheck_once_before_any_write(self):
        with TemporaryDirectory() as temp,Memory(Path(temp)/'db.sqlite') as memory:
            transport=OnlineTransport();transport.inspect_failures=1
            workflow=OnlineWorkflow(memory,RuleProvider(),OnlineTools(transport),now=lambda:transport.at)
            session=workflow.advance(workflow.create().id,e.message())
            self.assertEqual(session.phase,Phase.EXECUTING)
            self.assertEqual(transport.calls.count('inspect'),2);self.assertEqual(transport.calls.count('online_start'),1)

    def test_persistent_readiness_failure_stops_without_configuration(self):
        with TemporaryDirectory() as temp,Memory(Path(temp)/'db.sqlite') as memory:
            transport=OnlineTransport();transport.inspect_failures=2
            workflow=OnlineWorkflow(memory,RuleProvider(),OnlineTools(transport),now=lambda:transport.at)
            session=workflow.advance(workflow.create().id,e.message())
            self.assertEqual(session.phase,Phase.FAILED);self.assertIsNone(session.operation_id)
            self.assertEqual(transport.calls,['inspect','inspect'])

    def test_lost_update_ack_persists_claim_and_reconciles_without_model_or_write(self):
        with TemporaryDirectory() as temp,Memory(Path(temp)/'db.sqlite') as memory:
            transport=OnlineTransport();workflow=OnlineWorkflow(memory,RuleProvider(),OnlineTools(transport),now=lambda:transport.at)
            session=workflow.advance(workflow.create().id,e.message())
            self.assertEqual(session.phase,Phase.EXECUTING)
            transport.at+=timedelta(seconds=35);transport.lost=True
            session=workflow.change(session.id,e.message(changed=True))
            self.assertEqual(session.phase,Phase.UNKNOWN);self.assertTrue(session.update_claimed)
            with self.assertRaises(ValueError):workflow.change(session.id,e.message(changed=True))
            transport.finished=True;workflow.provider=None
            done=workflow.advance(session.id)
            self.assertEqual(done.phase,Phase.SUCCEEDED)
            self.assertEqual(transport.calls.count('online_start'),1);self.assertEqual(transport.calls.count('online_update'),1)

    def test_missing_event_requirement_remains_queryable_and_never_writes_update(self):
        with TemporaryDirectory() as temp,Memory(Path(temp)/'db.sqlite') as memory:
            transport=OnlineTransport();workflow=OnlineWorkflow(memory,RuleProvider(),OnlineTools(transport),now=lambda:transport.at)
            session=workflow.advance(workflow.create().id,e.message());transport.at+=timedelta(seconds=35)
            session=workflow.change(session.id,e.message(changed=True).replace('最低带宽6 Mbps，',''))
            self.assertEqual(session.phase,Phase.WAITING)
            self.assertNotIn('online_update',transport.calls)
            transport.finished=True;workflow.provider=None
            done=workflow.advance(session.id)
            self.assertEqual(done.phase,Phase.FAILED);self.assertEqual(done.result.restoration,'restored')


if __name__=='__main__':unittest.main()
