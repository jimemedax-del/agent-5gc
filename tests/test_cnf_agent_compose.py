"""Composition gates: actual planner/manifest and adversarial bound inputs."""
import copy
from datetime import datetime,timedelta,timezone
import importlib.util
from pathlib import Path
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch
from types import SimpleNamespace
import json
from services.cnf_agent.runtime.compose_contracts import ComposeGoal,ComposeExtraction,ComposeReply
from services.cnf_agent.legacy.compose_tools import ComposeTools
from services.cnf_agent.legacy.compose_workflow import ComposeWorkflow
from services.cnf_agent.runtime.memory import Memory
from services.cnf_agent.runtime.schemas import Source,Phase

ROOT=Path(__file__).resolve().parents[1]
item=importlib.util.spec_from_file_location('compose_test_runtime',ROOT/'scripts/cnf-compose-runtime.py')
r=importlib.util.module_from_spec(item);item.loader.exec_module(r)
p,f=r.p,r.f
AT=datetime(2026,11,1,10,tzinfo=timezone.utc)


def requests(destination='edge',cap=5):
    return [{'user_slot':'ue1','service_id':'video-test','destination':destination,'max_mbps':cap,'min_mbps':None,'priority':'normal'},
            {'user_slot':'ue2','service_id':'download-test','destination':'core','max_mbps':5,'min_mbps':None,'priority':'normal'}]


def observation():
    return {'observed_at':AT.isoformat(),'expires_at':(AT+timedelta(seconds=180)).isoformat(),
            'bindings':{'ue1':{'session_id':'s1'},'ue2':{'session_id':'s2'}},'fixture_ref':'fixture'}


class ComposeTests(unittest.TestCase):
    def test_route_helper_has_no_queue_management_identity_or_privilege(self):
        deployment=next(d for d in f.render() if d['kind']=='Deployment' and d['metadata']['name']==f.PROXY)
        containers=deployment['spec']['template']['spec']['containers']
        self.assertEqual({c['name'] for c in containers},{'envoy','route-manager'})
        manager=next(c for c in containers if c['name']=='route-manager')
        self.assertEqual(manager['securityContext']['runAsUser'],65532)
        self.assertTrue(manager['securityContext']['runAsNonRoot'])
        self.assertFalse(manager['securityContext']['capabilities'].get('add'))
        self.assertEqual(manager['securityContext']['capabilities']['drop'],['ALL'])

    def test_retired_rpc_cannot_start_a_job_or_touch_runtime(self):
        from services.cnf_agent.legacy import compose_worker
        for command,args in [('execute',{'mode':'compose'}),('online_start',{}),('online_preview',{}),
                             ('online_update',{}),('feedback_start',{}),('feedback_test_start',{}),('feedback_submit',{})]:
            with self.subTest(command=command),patch.object(compose_worker.jobs,'start') as start,patch.object(compose_worker,'runtime') as current:
                with self.assertRaisesRegex(ValueError,'retired'):
                    compose_worker.rpc({'command':command,'arguments':args})
                start.assert_not_called();current.assert_not_called()

    def test_retired_executor_rejects_before_creating_an_execution_directory(self):
        with TemporaryDirectory() as folder:
            target=Path(folder)/'uncreated'
            with self.assertRaisesRegex(ValueError,'retired'):
                r.run(target,[],{}, {},'unused')
            self.assertFalse(target.exists())

    def test_core_snapshot_does_not_query_retired_experiment_namespaces(self):
        pod = {'metadata': {'name': 'ueransim-ue-current', 'uid': 'ue-current'},
               'spec': {'nodeName': 'ran-test'},
               'status': {'phase': 'Running', 'podIP': '10.42.2.1',
                          'containerStatuses': [{'name': 'ue', 'containerID': 'container-current',
                                                 'restartCount': 0, 'ready': True, 'state': {'running': {}}}]}}
        with patch.object(f.core.m1, 'kube', return_value=SimpleNamespace(stdout=json.dumps({'items': [pod]}))) as query:
            state = f.core.snapshot()
        query.assert_called_once_with('-n', 'free5gc', 'get', 'pods', '-o', 'json')
        self.assertEqual(set(state), {'free5gc'})
        self.assertEqual(state['free5gc']['ueransim-ue-current']['uid'], 'ue-current')

    def test_route_and_cap_are_independent_and_not_experiment_ids(self):
        for dest in ('core','edge'):
            for cap in (2,5,8):
                batch=requests(dest,cap);plan=p.plan(batch,observation(),at=AT)
                self.assertEqual(plan['requests'],batch)
                self.assertEqual(plan['queues']['classes']['ue1']['ceil'],cap)
                self.assertEqual(plan['queues']['classes']['ue2']['ceil'],5)
                p.validate(plan,batch,observation(),at=AT)

    def test_changed_goals_sessions_or_plan_are_rejected(self):
        batch=requests();obs=observation();plan=p.plan(batch,obs,at=AT)
        for field in ('requests','bindings','queues','fixture_ref'):
            wrong=copy.deepcopy(plan);wrong[field]={}
            with self.assertRaises((ValueError,TypeError,KeyError)):p.validate(wrong,batch,obs,at=AT)
        new=copy.deepcopy(obs);new['bindings']['ue1']['session_id']='replacement'
        with self.assertRaises(ValueError):p.validate(plan,batch,new,at=AT)
        with self.assertRaises(ValueError):p.validate(plan,requests(cap=8),obs,at=AT)

    def test_expiration_and_future_creation_do_not_grant_authority(self):
        plan=p.plan(requests(),observation(),at=AT)
        for at in (AT+timedelta(seconds=31),AT-timedelta(seconds=1)):
            with self.assertRaises(ValueError):p.validate(plan,requests(),observation(),at=at)
        with self.assertRaises(ValueError):p.plan(requests(),observation(),at=AT+timedelta(seconds=181))

    def test_unknown_extra_and_unsupported_targets_rejected(self):
        for key,value in [('user_slot','ue3'),('service_id','shell'),('destination','host'),('max_mbps',True),('max_mbps',float('nan')),
                          ('max_mbps',6),('min_mbps',4),('priority','high')]:
            batch=requests();batch[0][key]=value
            with self.assertRaises(ValueError):p.plan(batch,observation(),at=AT)
        batch=requests();batch[0]['command']='delete'
        with self.assertRaises(ValueError):p.plan(batch,observation(),at=AT)
        with self.assertRaises(ValueError):p.plan([requests()[0]],observation(),at=AT)

    def test_shared_capacity_and_role_exchange(self):
        batch=requests(cap=8)
        batch[0].update(min_mbps=6,priority='high')
        batch[1].update(min_mbps=1.5,max_mbps=2,priority='low')
        for swap in (False,True):
            goals=copy.deepcopy(batch)
            if swap:goals[0]['user_slot'],goals[1]['user_slot']='ue2','ue1'
            plan=p.plan(goals,observation(),shared=True,at=AT)
            self.assertEqual(plan['queues']['classes']['ue2' if swap else 'ue1']['ceil'],8)
            self.assertEqual(plan['queues']['capacity'],10)
        batch[1].update(min_mbps=6,max_mbps=8)
        with self.assertRaises(ValueError):p.plan(batch,observation(),shared=True,at=AT)

    def test_manifest_is_dedicated_with_four_independent_servers(self):
        docs=f.render()
        self.assertTrue(all(d['metadata'].get('namespace',f.NS)==f.NS for d in docs))
        servers=[d for d in docs if d['kind']=='Deployment' and d['metadata']['name']!=f.PROXY]
        self.assertEqual({d['metadata']['name'] for d in servers},{f.backend(s,d) for s in ('ue1','ue2') for d in ('core','edge')})
        config=next(d for d in docs if d['kind']=='ConfigMap')['data']
        self.assertIn('path_config_source',config['envoy.yaml'])
        self.assertNotIn('permanentKey',config['envoy.yaml'])
        proxy=next(d for d in docs if d['kind']=='Deployment' and d['metadata']['name']==f.PROXY)
        initial=proxy['spec']['template']['spec']['initContainers'][0]
        self.assertEqual(initial['securityContext']['runAsUser'],65532)
        self.assertIn('mktemp /runtime/initial-lds.XXXXXX',initial['command'][2])
        self.assertIn('mv -f "$initial_routes" /runtime/lds.json',initial['command'][2])

    def test_queue_classifies_proxy_source_ports_and_updates_without_deleting_root(self):
        plan=p.plan(requests(),observation(),at=AT)
        lines=r.tc_commands(plan['queues'])
        filters=[line for line in lines if line.startswith('filter')]
        self.assertEqual(len(filters),2)
        self.assertIn('sport 15601',filters[0]);self.assertIn('sport 15602',filters[1])
        self.assertFalse(any('10.60.' in line for line in lines))
        updates=r.tc_commands(plan['queues'],update=True)
        self.assertEqual(len(updates),2)
        self.assertTrue(all(line.startswith('class change') for line in updates))
        self.assertFalse(any('del' in line or 'qdisc' in line for line in updates))

    def test_receiver_window_rejects_sender_data_and_incomplete_support(self):
        value={'start':{'test_start':{'reverse':1}},'intervals':[{'sum':{'start':i,'end':i+1,'seconds':1,'bytes':625000,'sender':False}} for i in range(30)]}
        self.assertEqual(r.receive_window(value,5,25)['mbps'],5)
        wrong=copy.deepcopy(value);wrong['intervals'][10]['sum']['sender']=True
        with self.assertRaises(ValueError):r.receive_window(wrong,5,25)
        wrong=copy.deepcopy(value);del wrong['intervals'][10]
        with self.assertRaises(ValueError):r.receive_window(wrong,5,25)

    def test_cleanup_marker_cannot_be_shell_injected(self):
        with self.assertRaises(ValueError):r.client_command('ue1',{'ip':'10.60.0.1'},30,'../bad;command')


def extraction():
    text='这是受控TCP下行组合实验。双方TCP下行，实验30秒，测量窗口20秒。UE1的视频测试业务video-test访问边缘edge，带宽上限5 Mbps，普通优先级；UE2的后台下载测试业务download-test访问中心core，带宽上限5 Mbps，普通优先级。'
    goals=[]
    for slot,service,site in [('ue1','video-test','edge'),('ue2','download-test','core')]:
        values={'user_slot':slot,'service_id':service,'destination':site,'direction':'downlink','protocol':'TCP',
                'max_bandwidth_mbps':5.0,'priority':'normal','valid_for_seconds':30,'measurement_window_seconds':20}
        quotes={'user_slot':slot.upper(),'service_id':service,'destination':site,'direction':'下行','protocol':'TCP',
                'max_bandwidth_mbps':'上限5 Mbps','priority':'普通优先级','valid_for_seconds':'实验30秒','measurement_window_seconds':'测量窗口20秒'}
        goals.append(ComposeGoal(**values,sources={k:Source(message_id='m1',quote=v) for k,v in quotes.items()}))
    return ComposeExtraction(scope='controlled_tcp_composition',scope_source=Source(message_id='m1',quote='受控TCP下行组合实验'),requests=tuple(goals)),text


class FakeModel:
    def __init__(self,value):self.value=value
    def extract_composition(self,messages,max_tokens):return ComposeReply(extraction=self.value,tokens=100)


class FakeTransport:
    release_id='a'*64
    def __init__(self):
        self.calls=[];self.running=True;self.lost=False;self.restored=True;self.tamper=False
    def call(self,command,args):
        self.calls.append(command)
        if command=='inspect':return observation()
        if command=='preview':return p.plan(args['requests'],args['observation'],at=AT)
        if command=='execute':
            self.payload={k:args[k] for k in ('requests','observation','plan','mode')};self.op=args['operation_id']
            if self.lost:raise RuntimeError('Lost reply')
        value=None
        if not self.running:
            targets={q['user_slot']:{'mbps':4.82,'cap_mbps':q['max_mbps'],'passed':True} for q in self.payload['requests']}
            if self.tamper:targets['ue1']['cap_mbps']=2
            value={'payload_hash':p.digest(self.payload),'plan_ref':self.payload['plan']['plan_ref'],'error':None,
                   'summary':{'outcome':'passed','restoration':'restored' if self.restored else 'failed',
                              'strict_final':self.restored,'plan_ref':self.payload['plan']['plan_ref'],
                              'unshaped_preflight':False,'targets':targets}}
        return {'operation_id':self.op,'status':'running' if self.running else 'completed','result':value,'evidence':'fixture'}


class ComposeWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'memory.sqlite'
        self.memory=Memory(self.path);self.addCleanup(self.memory.close)

    def start(self,value=None,text=None,transport=None):
        req,message=extraction();transport=transport or FakeTransport()
        workflow=ComposeWorkflow(self.memory,FakeModel(value or req),ComposeTools(transport),now=lambda:AT)
        session=workflow.advance(workflow.create().id,text or message)
        return workflow,transport,session

    def test_real_composition_mode_keeps_goals_and_survives_keyless_restart(self):
        workflow,transport,session=self.start()
        self.assertEqual(session.phase,Phase.EXECUTING)
        self.assertEqual(session.mode,'real_model_compose')
        transport.running=False
        with Memory(self.path) as reopened:
            done=ComposeWorkflow(reopened,None,ComposeTools(transport),now=lambda:AT).advance(session.id)
        self.assertEqual(done.phase,Phase.SUCCEEDED)
        self.assertEqual(done.usage.experiments,1)
        self.assertEqual(transport.calls.count('execute'),1)

    def test_ambiguous_wrong_scope_and_unsupported_minimum_never_query_network(self):
        req,text=extraction()
        sources=dict(req.requests[0].sources,min_bandwidth_mbps=Source(message_id='m1',quote='最低4 Mbps'))
        goal=req.requests[0].model_copy(update={'min_bandwidth_mbps':4.0,'sources':sources})
        for value,message in [(req.model_copy(update={'ambiguities':('目的地不清',)}),text),
            (req.model_copy(update={'scope_source':None}),text),
            (req.model_copy(update={'requests':(goal,req.requests[1])}),text+'最低4 Mbps')]:
            _,transport,session=self.start(value,message)
            self.assertIn(session.phase,(Phase.WAITING,Phase.REJECTED))
            self.assertEqual(transport.calls,[])

    def test_other_users_destination_cannot_be_borrowed(self):
        req,text=extraction();goal=req.requests[0]
        wrong=goal.model_copy(update={'destination':'core','sources':dict(goal.sources,destination=req.requests[1].sources['destination'])})
        _,transport,session=self.start(req.model_copy(update={'requests':(wrong,req.requests[1])}),text)
        self.assertEqual(session.phase,Phase.WAITING);self.assertEqual(transport.calls,[])

    def test_lost_receipt_queries_once_without_replay(self):
        transport=FakeTransport();transport.lost=True
        workflow,transport,session=self.start(transport=transport)
        self.assertEqual(session.phase,Phase.EXECUTING)
        transport.running=False
        self.assertEqual(workflow.advance(session.id).phase,Phase.SUCCEEDED)
        self.assertEqual(transport.calls.count('execute'),1)

    def test_tampered_results_and_failed_restoration_never_pass(self):
        for attribute,phase in [('tamper',Phase.UNKNOWN),('restored',Phase.RESTORE_FAILED)]:
            workflow,transport,session=self.start();transport.running=False
            setattr(transport,attribute,attribute=='tamper')
            self.assertEqual(workflow.advance(session.id).phase,phase)


if __name__=='__main__':unittest.main()
