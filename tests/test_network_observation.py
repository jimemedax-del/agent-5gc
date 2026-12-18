"""No live cluster, API tokens or data files required."""
import json
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from http.server import ThreadingHTTPServer

from services.cluster_dashboard.network_observation import control_plane, user_plane
from services.cluster_dashboard.network_observation.events import History, Timeline
from services.cluster_dashboard.network_observation.topology import event, now
from services.cluster_dashboard.server import Store, handler


class NetworkObservationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store()
        self.obs = self.store.observer
        self.obs.root = self.root
        self.obs.history = History(self.root / 'test')
        self.obs.log_state = ([], [])
        self.obs.mapping = {'ue37': ['campus-sensor']}
        self.store.data = dict(observedAt=now(), pods=[
            {'id': key, 'component': key, 'name': name, 'ready': True}
            for key,name in [('UE37','campus-sensor-a'), ('gNB','radio'), ('UPF','upf')]])
        self.job = dict(mode='live', id='abc123456789', status='running', phase='policy',
                        retentionState='running', stages=[])
        self.folder = self.root / 'agent-live-evidence' / self.job['id']
        self.folder.mkdir(parents=True)
        self.store.agent.state = Mock(return_value={'turns':[self.job], 'resident':{}})

    def serve(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler(self.store, 0))
        port = server.server_address[1]
        server.RequestHandlerClass = handler(self.store,port)
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{port}/api/network/'

    def test_new_business_two_chains_without_core_changes(self):
        base = self.serve()
        def get(path):
            with urlopen(base + path) as res:
                return json.load(res)
        paths = [dict(service_id=name, slot='ue37', hops=hops, at=now(), kind='planned')
                 for name,hops in [('sound',['denoise','mix','encode']), ('metrics',['normalize','archive'])]]
        def emit(kind):
            for row in paths:
                row.update(kind=kind, at=now(), evidence_refs=['sha256:' + 'b'*64]*(len(row['hops'])-1))
            (self.folder / 'network-paths.json').write_text(json.dumps({'version':1,'paths':paths}))
            self.obs.refresh()
            return get('current')['frame']
        for kind in ('planned', 'configured', 'observed'):
            f = emit(kind)
            links = [e for e in f['user']['edges'] if e['kind'] == kind]
            self.assertEqual(len(links), 3)
            self.assertEqual([e['service'] for e in links], ['sound','sound','metrics'])
            self.assertTrue(all(e['forward'] == (kind=='observed') for e in links))
            self.assertEqual(sum(e['kind']==kind for e in f['events']),3)
        previous = get('history')['entries'][0]
        self.assertTrue(previous['matches'])
        self.assertFalse(any(e.get('service') for e in emit('withdrawn')['user']['edges']))
        replay = get(previous['id'])['frame']
        self.assertTrue(replay['replay'])
        self.assertEqual(replay['user'], f['user'])
        self.assertFalse(any(s in json.dumps(replay) for s in ('token', 'supi', 'imsi-')))
        with self.assertRaises(HTTPError) as err:
            urlopen(Request(base + 'current', headers={'Origin':'https://outside.example'}))
        self.assertEqual(err.exception.code,403)
        for path in ['../secrets','../history','ab'*12]:
            with self.assertRaises(HTTPError):
                get(path)

    def test_live_progress_is_bounded_to_running_job(self):
        self.job.update(createdAt=now(), messages=['private text'], stages=[
            dict(id='policy', status='running', title='配置', index=1)])
        self.obs.refresh()
        self.assertTrue(self.obs.active())
        frame = self.obs.latest
        self.assertEqual(frame['activity'], dict(id=self.job['id'], startedAt=self.job['createdAt'],
                                                 stage='policy', index=1, total=1))
        self.assertEqual(frame['events'], [])
        self.assertEqual(frame['job']['stages'], [dict(id='policy', status='running', elapsedMs=None)])
        self.assertNotIn('private text', json.dumps(frame))
        self.job.update(status='completed', retentionState='retained')
        self.obs.refresh()
        self.assertFalse(self.obs.active())
        self.assertIsNone(self.obs.latest['activity'])
        self.assertEqual(frame['activity']['stage'], 'policy')

    def test_completed_steps_survive_poll_gap_without_implying_traffic(self):
        self.obs.functions = {'mask': {'kind':'transform'}, 'compress': {'kind':'encode'},
                              'cap': {'plane':'control'}}
        self.obs.names = {'mask':'脱敏', 'compress':'压缩', 'cap':'配额'}
        ids = ['decision','validate','dispatch','container','policy','effective']
        stages = [dict(id=s,index=i,status='idle') for i,s in enumerate(ids,1)]
        stages[0].update(status='running', details=[dict(group='业务链方案',
            items=['UE37 遥测：脱敏 → 压缩 → 配额'])])
        self.job.update(createdAt=now(), phase='decision', stages=stages)
        self.obs.refresh()
        start = self.obs.history.list()[0]['id']
        for s in stages[:4]:
            s.update(status='done', elapsedMs=0.12)
        stages[4]['status'] = 'running'
        self.job['phase'] = 'policy'
        self.obs.refresh()
        self.obs.refresh()
        self.assertEqual([e['target'] for e in self.obs.latest['user']['edges'] if e['kind']=='planned'],
                         ['UE37/mask','UE37/compress'])
        for s in stages[4:]:
            s.update(status='done',elapsedMs=4500)
        self.job.update(status='completed',phase='idle',finishedAt=now(),retentionState='retained')
        step = dict(slot='ue37',min_mbps=3,policy_action='reused',apply_status='completed',
                    verified_installed=True,service_id='telemetry')
        report = dict(recorded_at=now(),live_execution=dict(steps=[step],steer_checks=[
            dict(slot='ue37',status='ready',gateway_instance='private-data')]))
        (self.folder/'summary.json').write_text(json.dumps(report))
        self.obs.refresh()
        frame = self.obs.latest
        self.assertEqual([s['id'] for s in frame['job']['stages'] if s['status']=='done'],ids)
        self.assertEqual(frame['job']['stages'][1]['elapsedMs'],0.12)
        self.assertEqual(self.obs.history.get(start)['job']['stages'][1]['status'],'idle')
        self.assertCountEqual([(e['plane'],e['kind']) for e in frame['events']],
                              [('user','planned'),('user','ready'),('control','action'),('control','configured')])
        self.assertTrue(any('复用' in e['title'] for e in frame['events']))
        self.assertEqual([e['kind'] for e in frame['user']['edges'] if e.get('jobId')], ['planned','planned'])
        self.assertNotIn('private-data',json.dumps(frame))
        for action in ('created','updated','reused'):
            step.update(policy_action=action,apply_status='failed',verified_installed=False)
            self.assertEqual([e['kind'] for e in user_plane.summary_events(report)], ['ready','error'])

    def test_structured_chains_keep_distinct_hops_and_share_only_the_pod(self):
        from types import SimpleNamespace as NS
        from services.cnf_agent.orchestrator.web_backend import _service_chains
        self.obs.functions = {'sanitize':dict(kind='sanitize'),'audit':dict(plane='control')}
        self.store.data['pods'].append(dict(id='shared',name='sanitize-a',node='edge',component='function',
                                             labels={'r3.cnf/function-kind':'sanitize'},ready=True))
        flows = {'telemetry':['sanitize','audit','compress','sanitize'],
                 'documents':['sanitize','sign'], 'excluded':['sign']}
        output = NS(intents=[NS(key=k,intent=NS(user_slot='ue37',business=k)) for k in flows],
                    chains=[NS(intent_key=k,steps=[NS(function_id=f,node='edge',activation='planned')
                                                   for f in hops]) for k,hops in flows.items()])
        outcome = NS(proposal=NS(model_output=output,service_id_map={k:k for k in flows}),
                     validation=NS(status='passed',preparation_intent_keys=['telemetry','documents']))
        self.job.update(createdAt=now(),serviceChains=_service_chains(outcome),
                        stages=[dict(id='validate',status='done')])
        self.obs.refresh()
        graph = self.obs.latest['user']
        self.assertEqual([n['functionId'] for n in graph['nodes'] if n.get('functionId')],
                         ['sanitize','compress','sanitize','sanitize','sign'])
        self.assertEqual(len([n for n in graph['nodes'] if n['pod']=='shared' and n['ready']]),3)
        chains = [e for e in graph['edges'] if e.get('jobId')]
        self.assertEqual(len({e['target'] for e in chains}),5)
        self.assertEqual(sum(e['source']=='UPF' for e in chains),2)
        self.assertEqual({e['service'] for e in chains},{'telemetry','documents'})
        self.assertNotIn('service',next(n for n in graph['nodes'] if n['id']=='UPF'))
        self.job.update(status='completed',passed=True,finishedAt=now(),retentionState='pending_choice')
        for retention in ['pending_choice','retained','retained']:
            self.job['retentionState'] = retention
            self.obs.refresh()
            self.assertEqual(self.obs.latest['user']['edges'],graph['edges'])
        self.store.data['pods'][-1]['ready'] = False
        self.obs.refresh()
        self.assertTrue(all(not n['ready'] for n in self.obs.latest['user']['nodes'] if n['pod']=='shared'))
        self.job['retentionState'] = 'reset'
        self.obs.refresh()
        self.assertFalse(any(e.get('jobId') for e in self.obs.latest['user']['edges']))
        self.assertTrue(any(e['kind']=='planned' for e in self.obs.latest['events']))
        outcome.validation.status = 'failed'
        self.assertEqual(_service_chains(outcome),[])

    def test_partial_receipt_only_supersedes_its_own_plan(self):
        chains = [dict(slot='ue37', service=key, label=key,
                       steps=[dict(functionId='normalize'), dict(functionId=key)])
                  for key in ('index', 'archive')]
        self.job.update(serviceChains=chains, stages=[dict(id='validate', status='done')])
        self.obs.functions = {'normalize': dict(kind='transform'), 'other': dict(kind='transform')}
        pod = dict(id='shared', name='transform', component='function', ready=True,
                   labels={'r3.cnf/function-kind': 'transform'})
        self.store.data['pods'].append(pod)
        self.obs.refresh()
        self.assertFalse(any(n['pod'] == 'shared' for n in self.obs.latest['user']['nodes']))
        pod['labels']['r3.cnf/function-id'] = 'normalize'
        path = dict(slot='ue37', service_id='index', at=now(), hops=['normalize', 'index'],
                    evidence_refs=['sha256:'+'a'*64])
        for kind in ('configured', 'observed', 'withdrawn'):
            payload = dict(version=1, paths=[dict(path, kind=kind)])
            (self.folder / 'network-paths.json').write_text(json.dumps(payload))
            self.obs.refresh()
            graph = self.obs.latest['user']
            self.assertEqual(sum(n['pod']=='shared' for n in graph['nodes']), 1 if kind=='withdrawn' else 2)
            self.assertEqual([e['kind'] for e in graph['edges'] if e.get('service')=='archive'],
                             ['planned', 'planned'])
            self.assertEqual([e['kind'] for e in graph['edges'] if e.get('service')=='index'],
                             [] if kind=='withdrawn' else [kind, 'reference'])
        row = dict(source='UE37/normalize', target='UE37/index', slot='UE37')
        user_plane.bind_receipts(chains + [dict(chains[0], service='another')], [row], [])
        self.assertNotIn('service', row)
        user_plane.bind_receipts(chains, [row], [])
        self.assertEqual(row['service'], 'index')

    def test_control_bridge_streams_directions_and_never_replays_old_installations(self):
        import sys
        from services.cnf_agent.orchestrator import live_runner
        # Run the same standalone script through a real subprocess pipe, with no SSH or network.
        script = live_runner.REMOTE_EXEC_SCRIPT.read_text(encoding='utf-8').split("if __name__ ==")[0]
        script += """
trace = ControlTrace(True)
class Stub:
    status = 200
    def open(self, req, timeout):
        if req == 'bad': raise TimeoutError('no response')
        return self
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self): return b'{"secret":"do-not-forward","session_evidence_ref":"session"}'
    def get(self, ref):
        return {'version':'r3-smf-pdu-context-observation-v1',
                'content':{'observed_at':datetime.now(timezone.utc).isoformat(), 'response':{'status':200}}}
stub=Stub()
print('CNF-CONTROL not-json',file=sys.stderr)
print('diagnostic',file=sys.stderr)
trace.request(stub, 'ok', 2, 'state', stub, 0)
try: trace.request(stub, 'bad', 2, 'apply', stub, 0)
except TimeoutError: pass
print('{"passed":true}')
"""
        rows = []
        cfg = {'targets':[dict(slot='ue37', planned_service_id='telemetry', supi='private')]}
        result = live_runner._run_bridge([sys.executable, '-'], cfg, script, 8, rows.append)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)['passed'])
        self.assertEqual(result.stderr.strip(), 'diagnostic')
        self.assertEqual(len(rows), 5)
        self.assertNotIn('private', json.dumps(rows))
        self.assertNotIn('do-not-forward', json.dumps(rows))
        self.job.update(controlSignals=rows, createdAt=now())
        self.store.data['pods'].append(dict(component='SMF', id='smf', name='smf', ready=True))
        self.obs.refresh()
        frame = self.obs.latest
        pairs = {(e['source'], e['target']) for e in frame['control']['edges']}
        observed = [e for e in frame['events'] if e['kind'] == 'observed']
        self.assertEqual(len(observed), 4)
        self.assertEqual({(e['source'], e['target']) for e in observed},
                         {('Executor', 'Assure'), ('Assure', 'Executor'), ('SMF', 'Assure')})
        self.assertTrue(all(e['jobId']==self.job['id'] and e['slot']=='UE37' and e['service']=='telemetry'
                            for e in observed))
        self.assertTrue(all((e['source'],e['target']) in pairs or (e['target'],e['source']) in pairs
                            for e in observed))
        self.assertEqual([(e['source'], e['target']) for e in frame['events'] if e['kind']=='error'],
                         [('', 'Executor')])
        self.obs.refresh()
        self.assertEqual(len(self.obs.latest['events']), 5)

    def test_control_receipts_are_scoped_to_operation_and_verified_pfcp_pair(self):
        from services.cnf_agent.orchestrator.remote_assure_exec import ControlTrace, TRACE_OPS
        self.assertEqual(set(control_plane.OPERATIONS), TRACE_OPS)
        trace = ControlTrace(True)
        trace.emit = Mock()
        at = now()
        def record(kind, body, *refs):
            return dict(version='r3-native-'+kind+'-v1', content=body, evidence_refs=list(refs))
        rep = dict(type=53, sequence=9, cause=1, observed_at=now())
        req = dict(type=52, accepted=True, seid=6, sequence=9, observed_at=at, response=rep)
        policy = dict(wire=dict(seid=6, sequence=9, pdrs=[dict(pdr_id=22)]), attempt_ref='a')
        db = {
            'install':record('installed-policy',policy,'pcf','wire'),
            'pcf':record('pcf-create-response',dict(response=dict(status=201),observed_at=at,attempt_ref='a')),
            'wire':record('pfcp-wire-evidence',dict(messages=[dict(req,seid=10),req])),
            'check':record('policy-observation',dict(pcf_response=dict(status=200),observed_at=at)),
            'removed':record('policy-withdrawal',dict(policy_ref='install'),'cleanup'),
            'cleanup':record('pfcp-wire-evidence',dict(messages=[dict(req,removed_pdr_ids=[22])])),
        }
        store = Mock()
        store.get.side_effect = lambda ref,*args: db[ref]
        def inspect(op, refs):
            trace.emit.reset_mock()
            trace.receipts(store, {'result':{'policies':[{'evidence_refs':refs}]}}, op, 0)
            return [c.args[:2] for c in trace.emit.call_args_list]
        self.assertEqual(inspect('reuse-check',['install','check']), [('policy','reply')])
        self.assertEqual(inspect('apply',['install']), [('create','reply'),('pfcp-install','send'),('pfcp-install','reply')])
        self.assertEqual(inspect('withdraw',['removed']), [('pfcp-remove','send'),('pfcp-remove','reply')])
        rep['sequence'] = 8
        self.assertEqual(inspect('apply',['install']), [('create','reply')])
        self.assertEqual(inspect('withdraw',['removed']), [])

    def test_query_logs_are_scoped_read_only_and_redacted(self):
        stamp = now()
        def log(role, path, code=200, method='GET'):
            return (f'{stamp} [INFO][{role}][GIN] | {code} | 192.0.2.9 | {method} | '
                    f'/{path}/private-session-99 |  |')
        smf = 'nsmf-oam/v1/ue-pdu-session-info'
        pcf = 'npcf-policyauthorization/v1/app-sessions'
        for line in (log('PCF',smf),log('SMF',pcf),log('SMF',smf,method='POST'),
                     log('SMF',smf+'-unrelated'),log('SMF',smf+'/other')):
            self.assertFalse(list(control_plane.parse('SMF',line)))
        self.job.update(createdAt=stamp,finishedAt=now(),status='completed',retentionState='retained')
        self.obs.refresh()
        rows = list(control_plane.parse('SMF',log('SMF',smf,404)))
        rows += list(control_plane.parse('PCF',log('PCF',pcf)))
        self.obs.log_state = (rows+rows, [])
        self.obs.refresh()
        events = self.obs.latest['events']
        self.assertEqual({(e['target'],e['httpStatus'],e['kind']) for e in events},
                         {('SMF',404,'error'),('PCF',200,'query')})
        self.assertTrue(all(e['duringJobId']==self.job['id'] and 'jobId' not in e and
                            not e['source'] and not e['slot'] for e in events))
        self.assertNotIn('private-session',str(events))
        self.assertNotIn('192.0.2.9',str(events))
        self.assertEqual(len(self.obs.history.list()),2)
        self.assertEqual(self.obs.history.list()[0]['jobs'][0]['id'],self.job['id'])
        self.obs.refresh()
        self.assertEqual(self.obs.latest['snapshotJobs'], [])

    def test_snapshot_membership_and_identical_receipts_across_runs(self):
        base = datetime.now(timezone.utc)

        def stamp(offset):
            return (base + timedelta(seconds=offset)).isoformat()

        first = self.job
        first.update(createdAt=stamp(-12), messages=['private prompt'], token='private value')
        route = dict(slot='UE37', service_id='mix', kind='observed', at=stamp(-8),
                     hops=['filter','mix'], evidence_refs=['sha256:' + 'a'*64])
        payload = json.dumps({'version':1, 'paths':[route]})
        (self.folder / 'network-paths.json').write_text(payload)
        self.obs.refresh()
        self.assertEqual(self.obs.latest['job']['id'], first['id'])
        first.update(status='completed', retentionState='reset', finishedAt=stamp(-6))
        self.obs.refresh()
        self.assertTrue(any(e.get('jobId') == first['id'] and e['kind'] == 'withdrawn'
                            for e in self.obs.latest['events']))
        second = dict(first, id='def123456789', createdAt=stamp(-3), finishedAt=None,
                      status='running', retentionState='running')
        folder = self.folder.parent / second['id']
        folder.mkdir()
        (folder / 'network-paths.json').write_text(payload)
        self.store.agent.state.return_value['turns'].append(second)

        def signal(title, source, seen):
            row = event(stamp(source), 'control', 'log', title, 'sample', 'SMF', 'UPF')
            return dict(row, seenAt=stamp(seen))

        self.obs.log_state = ([signal('first',-9,-8), signal('delayed',-7,-1),
                               signal('second',-2,-1), signal('idle',-5,-4)], [])
        self.obs.refresh()
        frame = self.obs.latest
        self.assertEqual([j['id'] for j in frame['snapshotJobs']], [second['id']])
        self.assertEqual({e['jobId'] for e in frame['user']['edges'] if e.get('service')}, {second['id']})
        receipts = {e['jobId']:e['id'] for e in frame['events'] if e['plane'] == 'user'}
        self.assertEqual(set(receipts), {first['id'],second['id']})
        logs = [e for e in frame['events'] if e['category'] == 'log']
        self.assertFalse(any('jobId' in e for e in logs))
        self.assertEqual({e['title']:e.get('duringJobId') for e in logs},
                         dict(first=first['id'], second=second['id'], delayed=None, idle=None))
        second.update(status='completed', retentionState='retained', finishedAt=now())
        self.obs.refresh()
        self.obs.refresh()
        self.assertEqual(self.obs.latest['snapshotJobs'], [])
        route.update(at=now())
        (folder / 'network-paths.json').write_text(json.dumps({'version':1,'paths':[route]}))
        self.obs.refresh()
        index_job = {k:v for k,v in self.obs.latest['job'].items() if k != 'stages'}
        self.assertEqual(self.obs.latest['snapshotJobs'], [index_job])
        db = History(self.root/'test')
        entries = db.list()
        self.assertEqual([r['jobs'][0]['retentionState'] for r in entries],
                         ['retained','retained','running','reset','running'])
        self.assertEqual(entries[2]['matches'], [receipts[second['id']]])
        self.assertEqual(entries[-1]['matches'], [receipts[first['id']]])
        self.assertNotIn('private', json.dumps([db.get(r['id']) for r in entries]))

    def test_running_capture_continues_during_replay_then_stops_grouping_idle_frames(self):
        self.job.update(createdAt=now())
        self.obs.refresh()
        history = self.obs.history
        first = history.list()[0]['id']
        self.obs.refresh()
        self.assertEqual(len(history.list()), 1)
        self.assertTrue(self.obs.get(first)[1]['frame']['replay'])
        history.last_at -= 6
        self.obs.refresh()
        self.assertEqual(len(history.list()), 2)
        self.assertTrue(all(f['jobs'][0]['id'] == self.job['id'] for f in history.list()))
        self.job.update(status='completed', retentionState='retained', finishedAt=now())
        self.obs.refresh()
        history.last_at -= 6
        self.obs.refresh()
        self.assertEqual(len(history.list()), 3)
        history.last_at -= 300
        self.obs.refresh()
        self.assertEqual(history.list()[0]['jobs'], [])
        self.assertEqual(history.list()[1]['jobs'][0]['status'], 'completed')

    def test_missing_or_unmatched_evidence(self):
        route = dict(slot='UE37', service_id='mix', kind='observed', at=now(), hops=['a','b'])
        file = self.folder / 'network-paths.json'
        for payload in ('{', json.dumps({'version':1,'paths':[route]})):
            file.write_text(payload)
            self.obs.refresh()
            self.assertTrue(self.obs.latest['issues'])
            self.assertFalse(any(e['kind']=='observed' for e in self.obs.latest['user']['edges']))

    def test_http_binding_and_cleanup(self):
        stamp = now()
        ue = dict(name='campus-sensor-1',uid='runtime')
        route = dict(observed_at=stamp,instance_ids=['instance'],service_ids=['svc'],ref='r',state='installed')
        prep = dict(route=route,binding_ref='x',basis=dict(service_id='svc',ue_runtime_binding=ue))
        gw = dict(binding_ref='x',service_id='svc',outcome='response_received',recorded_at=stamp,
                  downstream_response_received=True,backend_status=200,event_id='id',
                  route_ref='rr',request_sha256='h')
        up = dict(route=route,gateway_event=gw,client={'event_id':'id'},ingress={'sha256':'h'},
                  ue_runtime_binding=ue,records=[dict(version='r3-http-business-route-v1',ref='rr',
                                                      binding_ref='x',service_id='svc')])
        def write(name, obj):
            (self.folder / (name+'.json')).write_text(json.dumps(obj))
        def check():
            return user_plane.route_evidence(self.folder,self.obs.mapping,{}, {})
        write('prepared',prep)
        self.assertEqual(check()[1][0]['kind'],'configured')
        write('upload',dict(up,route=dict(route,instance_ids=['other'])))
        self.assertEqual(check()[1][0]['kind'],'configured')
        write('upload',up)
        self.assertEqual(check()[1][0]['kind'],'observed')
        self.assertFalse(any(e['category']=='交付' for e in check()[0]))
        download = dict(client=dict(status=200,received_bytes=64),bytes=64,ended_at=stamp,ue_runtime_binding=ue)
        write('download',dict(download,bytes=65))
        self.assertFalse(any(e['category']=='交付' for e in check()[0]))
        write('download',download)
        self.assertIn('下载完成',check()[0][-1]['title'])
        write('summary',dict(passed=True,delivery_measurement_ref='verified'))
        self.assertIn('交付核验通过',check()[0][-1]['title'])
        for binding in ['wrong','x']:
            write('gateway-cleanup',dict(route_absent=True,withdrawal=dict(
                state='absent',observed_at=stamp,binding_ref=binding,removed_route_ref='rr')))
            rows, paths = check()
            self.assertFalse(paths)
            self.assertEqual(rows[-1]['kind'], 'withdrawn' if binding=='x' else 'error')

    def test_log_allow_list_and_deduplication(self):
        stamp = now()
        message = 'Received PFCP Session Modification Response'
        raw = f'{stamp} [INFO][SMF][PduSess][supi:imsi-123] {message}'
        for bad in (raw+' failed',raw.replace('INFO','WARN'),raw.replace(message,'No response: '+message)):
            self.assertFalse(list(control_plane.parse('SMF',bad)))
        timeline = Timeline()
        rows = timeline.merge(control_plane.parse('SMF',raw+'\n'+raw))
        self.assertEqual(len(rows),1)
        self.assertEqual((rows[0]['source'],rows[0]['target']),('UPF','SMF'))
        self.assertNotIn('imsi',str(rows))

    def test_replay_is_read_only_and_stale_pauses(self):
        self.store.source = 'replay'
        self.obs.history = None
        self.obs.refresh()
        self.store.agent.state.assert_not_called()
        self.assertTrue(self.obs.latest['replay'])
        self.store.error = 'disconnected'
        self.obs.refresh()
        self.assertTrue(self.obs.get('current')[1]['error'])

    def test_bounded_archive_restart_and_integrity(self):
        self.obs.refresh()
        db = History(self.root/'rotation',limit=2)
        for i in range(3):
            db.save(dict(self.obs.latest,label=str(i)))
        stamp = next(db.path.glob('*.json')).stat().st_mtime_ns
        for path in db.path.glob('*.json'):
            os.utime(path, ns=(stamp, stamp))
        reopened = History(self.root/'rotation')
        self.assertEqual([r['label'] for r in reopened.list()],['2','1'])
        file_id = reopened.list()[0]['id']
        (reopened.path / (file_id+'.json')).write_text('{}')
        with self.assertRaises(ValueError):
            reopened.get(file_id)

    def test_tunnel_restarts_and_counter_rollback(self):
        reader = user_plane.TunnelReader('test')
        traffic = dict(uid='v1',index=3,name='tun')
        pod = dict(id='ue37',ready=True,name='campus-sensor-1',namespace='test',
                   interfaceTraffic=[traffic], containers=[dict(name='app')])
        with patch('subprocess.run') as run, patch('time.monotonic',side_effect=range(5)):
            for i,val in enumerate([0, 125000, 500, 900, 1000]):
                run.return_value.stdout=json.dumps([dict(ifname='tun',ifindex=3,stats64={
                    'rx':{'bytes':val}, 'tx':{'bytes':0}})])
                if i == 3:
                    traffic['uid']='v2'
                sample=reader.sample([pod],self.obs.mapping)
                if i == 1:
                    self.assertEqual(sample['UE37'][2],1)
                elif i < 4:
                    self.assertFalse(sample)
