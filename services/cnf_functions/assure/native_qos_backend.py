"""Existing PCF → SMF → PFCP → adopted UPF adapter; never writes tc rules.

The trusted caller supplies a held shared-window identity. Session checks use
the live SMF SMContext UUID resource; an IP address is never a session lifetime.
"""
from contextlib import closing
from decimal import Decimal
import hashlib
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

from services.cnf_functions.common.function_host import private_record
from services.cnf_functions.common.function_instance import now
from services.cnf_functions.assure.native_pfcp import decode as decode_pfcp

NAMESPACE = 'free5gc'
DEPLOYMENTS = {'upf': 'free5gc-helm-free5gc-upf-upf', 'smf': 'free5gc-helm-free5gc-smf-smf',
               'pcf': 'free5gc-helm-free5gc-pcf-pcf'}
SERVICES = {'smf': 'free5gc-helm-free5gc-smf-service', 'pcf': 'free5gc-helm-free5gc-pcf-service'}
AUTH_PATH = '/npcf-policyauthorization/v1/app-sessions'

UPF_PROCESS = r'''
import json,pathlib
result=[]
for p in pathlib.Path('/proc').iterdir():
 if not p.name.isdigit():continue
 try:
  command=p.joinpath('cmdline').read_bytes().split(b'\0')
  if command and pathlib.PurePosixPath(command[0].decode()).name=='oai_upf':
   result.append({'pid':int(p.name),'start_ticks':p.joinpath('stat').read_text().rsplit(')',1)[1].split()[19],
                  'executable':str(p.joinpath('exe').resolve()),'arguments':[x.decode() for x in command if x]})
 except (OSError,UnicodeError):pass
assert len(result)==1,'Expected one adopted UPF process'
print(json.dumps(result[0]))
'''
CAPTURE_START = r'''
import base64,hashlib,json,os,pathlib,select,signal,subprocess,sys,time
v=payload;os.umask(0o077)
root=pathlib.Path('/tmp/r3-assurance')/v['capture_id'];root.mkdir(parents=True,exist_ok=False)
command=['tcpdump','--immediate-mode','-U','-n','-s','0','-i','eth0','-w',str(root/'pfcp.pcap'),'udp port 8805']
with (root/'stderr.log').open('xb') as log:
 p=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=log,stderr=log,close_fds=True)
 try:
  ticks=pathlib.Path('/proc',str(p.pid),'stat').read_text().rsplit(')',1)[1].split()[19]
  handle={'capture_id':v['capture_id'],'pid':p.pid,'start_ticks':ticks,'command':command,'root':str(root)}
  with (root/'handle.json').open('x') as f:json.dump(handle,f)
  deadline=time.monotonic()+5
  while not (root/'pfcp.pcap').exists() or (root/'pfcp.pcap').stat().st_size<24:
   if p.poll() is not None or time.monotonic()>deadline:raise RuntimeError('Owned PFCP capture did not become ready')
   time.sleep(.05)
  print(json.dumps(handle),flush=True)
  if select.select([sys.stdin],[],[],30)[0]:sys.stdin.readline()
 finally:
  if p.poll() is None:p.send_signal(signal.SIGINT)
  p.wait(timeout=8)
raw=(root/'pfcp.pcap').read_bytes();assert 24<=len(raw)<=8*1024*1024,'Invalid bounded PFCP observation'
print(json.dumps({'data':base64.b64encode(raw).decode(),'sha256':hashlib.sha256(raw).hexdigest(),
 'stderr':(root/'stderr.log').read_text()[-1500:],'root':str(root),'handle':handle}),flush=True)
'''
CAPTURE_REMOVE = r'''
import hashlib,json,pathlib
v=payload;root=pathlib.Path('/tmp/r3-assurance')/v['capture_id']
assert root.resolve().parent==pathlib.Path('/tmp/r3-assurance').resolve()
assert hashlib.sha256((root/'pfcp.pcap').read_bytes()).hexdigest()==v['sha256'],'Capture bytes changed before cleanup'
for name in ('handle.json','pfcp.pcap','stderr.log'):root.joinpath(name).unlink()
root.rmdir()
print(json.dumps({'temporary_capture_files_removed':True}))
'''
CAPTURE_PEEK = r'''
import base64,json,pathlib
root=pathlib.Path('/tmp/r3-assurance')/payload['capture_id']
assert root.resolve().parent==pathlib.Path('/tmp/r3-assurance').resolve()
with (root/'pfcp.pcap').open('rb') as f:raw=f.read(8*1024*1024+1)
assert len(raw)<=8*1024*1024,'PFCP capture exceeded its bound'
print(json.dumps({'data':base64.b64encode(raw).decode()}))
'''


def rates_kbps(text):
    match = re.fullmatch(r'([0-9.]+)([kmg]?bit)', text, re.I)
    if not match:
        raise ValueError('Unknown native tc rate representation')
    value = Decimal(match[1]) * {'bit': Decimal('.001'), 'kbit': 1, 'mbit': 1000, 'gbit': 1000000}[match[2].lower()]
    if value != int(value) or value < 0:
        raise ValueError('Native rate cannot be read as exact whole kbps')
    return int(value)


def native_classes(text):
    result = []
    for line in text.splitlines():
        if not line.startswith('class htb '):
            continue
        match = re.match(r'class htb (\S+) (root|parent (\S+)).*?\brate (\S+) ceil (\S+)', line)
        if not match:
            raise ValueError('Incomplete native HTB class observation')
        result.append({'class_id': match[1], 'parent': match[3], 'rate_kbps': rates_kbps(match[4]), 'ceil_kbps': rates_kbps(match[5])})
    if len({r['class_id'] for r in result}) != len(result):
        raise ValueError('Duplicate native class identities')
    return result


def require_window(window):
    """Verify the actual operator-held flock, not a self-reported JSON flag."""
    path = Path.home() / '.work/cnf-planner-live.lock'
    if Path(window['lock']).resolve() != path.resolve():
        raise ValueError('Window points outside the shared experiment lock')
    process = Path('/proc', str(window['pid']))
    if process.stat().st_uid != os.geteuid() or process.joinpath('stat').read_text().rsplit(')', 1)[1].split()[19] != window['start_ticks']:
        raise ValueError('Shared-window process identity changed')
    stat = path.stat();device = f'{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}:{stat.st_ino}'
    locked = any(line.split()[1:3] == ['FLOCK', 'ADVISORY'] and line.split()[4] == str(window['pid'])
                 and line.split()[5] == device for line in Path('/proc/locks').read_text().splitlines())
    if not locked:
        raise ValueError('The supplied shared-window process does not own the actual flock')
    if (Path.home() / '.work/cnf-native-qos/window.json').exists():
        raise ValueError('An incompatible native maintenance window is active')


class NativeBackend:
    def __init__(self, store, root):
        self.store, self.root = store, Path(root)
        self.capture_processes = {}
        os.environ.setdefault('KUBECONFIG', str(Path.home() / '.kube/config'))
        spec = importlib.util.spec_from_file_location('r3_native_baseline', self.root / 'scripts/upf-runtime.py')
        module = importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        self.baseline = module
        self.profile = json.loads((self.root / 'infra/upf/native-qos-development.json').read_text())
        with closing(store.connect()) as db:
            db.execute('CREATE TABLE IF NOT EXISTS native_attempts(attempt_ref TEXT PRIMARY KEY,binding_ref TEXT,service_id TEXT,uri TEXT,stage TEXT,policy_ref TEXT)')
            db.commit()

    def kube(self, *args, data=None, timeout=35):
        value = subprocess.run(['kubectl', '--request-timeout=8s', *args], input=data,
            capture_output=True, timeout=timeout)
        if value.returncode:
            raise RuntimeError('Native backend observation/control failed: ' + value.stderr.decode(errors='replace')[-1000:])
        return value.stdout.decode()

    def pod(self, kind):
        deploy = json.loads(self.kube('-n', NAMESPACE, 'get', 'deploy', DEPLOYMENTS[kind], '-o', 'json'))
        selector = ','.join(k + '=' + v for k, v in deploy['spec']['selector']['matchLabels'].items())
        pods = json.loads(self.kube('-n', NAMESPACE, 'get', 'pods', '-l', selector, '-o', 'json'))['items']
        if len(pods) != 1 or pods[0]['metadata'].get('deletionTimestamp') or not pods[0]['status'].get('containerStatuses') or not all(c.get('ready') for c in pods[0]['status']['containerStatuses']):
            raise ValueError('Native control/data-plane carrier is not unambiguously ready')
        return pods[0]

    def upf_python(self, pod, source, payload=None):
        program = ('payload=' + repr(payload) + '\n' if payload is not None else '') + source
        return json.loads(self.kube('-n', NAMESPACE, 'exec', '-i', pod['metadata']['name'], '--',
                                   'python3', '-', data=program.encode(), timeout=25))

    @staticmethod
    def api(url, method='GET', value=None):
        request = urllib.request.Request(url, data=json.dumps(value).encode() if value is not None else None,
            method=method, headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                raw = response.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise ValueError('Native control response exceeds the registered bound')
                return {'status': response.status, 'location': response.headers.get('Location'),
                        'body': json.loads(raw) if raw else None}
        except urllib.error.HTTPError as error:
            return {'status': error.code, 'body': error.read(65536).decode(errors='replace'), 'location': None}

    def observe(self):
        adopted = self.baseline.observe(lambda *args: self.kube(*args))
        if adopted['kind'] != 'oai-native':
            raise ValueError('This adapter requires the adopted native development UPF')
        pods = {kind: self.pod(kind) for kind in DEPLOYMENTS}
        services = {kind: json.loads(self.kube('-n', NAMESPACE, 'get', 'svc', name, '-o', 'json')) for kind, name in SERVICES.items()}
        process = self.upf_python(pods['upf'], UPF_PROCESS)
        body = {'carriers': {kind: {'pod_uid': pod['metadata']['uid'],
            'containers': [{'container_id': c['containerID'], 'restart_count': c['restartCount'], 'image_id': c['imageID']}
                           for c in pod['status']['containerStatuses']]} for kind, pod in pods.items()}, 'upf_process': process,
            'services': {kind: {'uid': svc['metadata']['uid'], 'ip': svc['spec']['clusterIP'], 'ports': svc['spec']['ports']}
                         for kind, svc in services.items()}, 'baseline': adopted}
        generation = private_record(self.store, 'r3-native-backend-generation-v1', body)
        classes_text = self.kube('-n', NAMESPACE, 'exec', pods['upf']['metadata']['name'], '--', 'tc', '-s', 'class', 'show', 'dev', 'eth0')
        classes = native_classes(classes_text)
        root = [c for c in classes if c['class_id'] == '1:fffe' and c['parent'] is None]
        if len(root) != 1 or root[0]['rate_kbps'] != self.profile['sharedCapacityKbps']:
            raise ValueError('Actual native capacity differs from the adopted shared budget')
        committed = sum(c['rate_kbps'] for c in classes if c['parent'] == '1:fffe')
        observation = private_record(self.store, 'r3-native-backend-observation-v1', {'generation_ref': generation['ref'],
            'observed_at': now(), 'classes': classes, 'classes_text': classes_text,
            'capacity_kbps': root[0]['rate_kbps'], 'committed_kbps': committed,
            'headroom_kbps': root[0]['rate_kbps'] - committed,
            'accounting': 'Count only immediate PDU parents of shared root; do not count leaf reservations again'}, [generation['ref']])
        return {'generation': generation, 'observation': observation, 'pods': pods, 'services': services, 'classes': classes}

    def session(self, observed, urn):
        if not re.fullmatch(r'urn:uuid:[a-f0-9-]{36}', urn):
            raise ValueError('Use an actual SMF context UUID resource')
        base = 'http://' + observed['services']['smf']['spec']['clusterIP'] + ':8080'
        response = self.api(base + '/nsmf-oam/v1/ue-pdu-session-info/' + urn)
        if response['status'] != 200 or response['body'].get('UpCnxState') != 'ACTIVATED':
            raise ValueError('The exact SMF PDU context is unavailable or inactive')
        body = response['body'];ipaddress.IPv4Address(body['PDUAddress'])
        generation = private_record(self.store, 'r3-smf-session-issuer-generation-v1', observed['generation']['content']['carriers']['smf'])
        identity = private_record(self.store, 'r3-pdu-session-lifetime-v1',
            {'sm_context_urn': urn, 'smf_generation_ref': generation['ref']}, [generation['ref']])
        evidence = private_record(self.store, 'r3-smf-pdu-context-observation-v1', {'session_ref': identity['ref'],
            'url': base + '/nsmf-oam/v1/ue-pdu-session-info/' + urn, 'response': response, 'observed_at': now()}, [identity['ref']])
        return {'session_ref': identity['ref'], 'sm_context_urn': urn, 'body': body, 'evidence_ref': evidence['ref']}

    def discover(self, observed):
        log = self.kube('-n', NAMESPACE, 'logs', observed['pods']['smf']['metadata']['name'], '--tail=2500')
        urns = sorted(set(re.findall(r'urn:uuid:[a-f0-9-]{36}', log)))
        result = []
        for urn in urns:
            try:
                result.append(self.session(observed, urn))
            except ValueError:
                continue
        return {'sessions': result, 'scope_complete': False, 'method': 'Known log resource IDs verified through current SMF OAM'}

    @staticmethod
    def media_request(session, gbr_kbps, mbr_kbps, af_app_id, callback):
        return {'ascReqData': {'supi': session['body']['Supi'], 'ueIpv4': session['body']['PDUAddress'],
            'dnn': session['body']['Dnn'], 'sliceInfo': {'sst': int(session['body']['Sst']), 'sd': session['body']['Sd']},
            'afAppId': af_app_id, 'suppFeat': '0', 'notifUri': callback,
            'medComponents': {'0': {'medCompN': 0, 'medType': 'VIDEO', 'fStatus': 'ENABLED',
                # The deployed PCF replaces both absent and zero GBR with MBR.
                # apply() requires a positive, explicitly accounted allocation.
                'marBwDl': str(mbr_kbps) + ' Kbps', 'mirBwDl': str(gbr_kbps) + ' Kbps',
                'medSubComps': {'0': {'fNum': 0, 'fDescs': ['permit out ip from 192.168.244.128 to assigned'],
                    'fStatus': 'ENABLED', 'flowUsage': 'NO_INFO'}}}}}}

    def capture_start(self, observed):
        capture_id = uuid4().hex
        program = 'payload=' + repr({'capture_id': capture_id}) + '\n' + CAPTURE_START
        # Keep the in-container parent alive until its tcpdump child is reaped.
        # An orphaned helper would leave zombies in the long-lived UPF Pod.
        process = subprocess.Popen(['kubectl', '-n', NAMESPACE, 'exec', '-i', observed['pods']['upf']['metadata']['name'],
            '--', 'python3', '-c', program], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        if not select.select([process.stdout], [], [], 10)[0]:
            process.kill();process.communicate(timeout=5)
            raise RuntimeError('Owned capture guard did not become ready')
        raw = process.stdout.readline()
        if not raw:
            _, error = process.communicate(timeout=5)
            raise RuntimeError('Owned capture guard failed: ' + error.decode(errors='replace')[-1000:])
        handle = json.loads(raw)
        if handle['capture_id'] != capture_id:
            process.kill();process.communicate(timeout=5)
            raise RuntimeError('Capture guard identity differs')
        self.capture_processes[capture_id] = process
        return handle

    def capture_stop(self, observed, handle):
        import base64
        process = self.capture_processes.pop(handle['capture_id'])
        try:
            output, error = process.communicate(b'stop\n', timeout=45)
        except subprocess.TimeoutExpired:
            process.kill();process.communicate(timeout=5)
            raise RuntimeError('Reconcile the bounded owned capture; its guard response is unknown')
        if process.returncode:
            raise RuntimeError('Owned capture guard failed: ' + error.decode(errors='replace')[-1000:])
        record = json.loads(output)
        if record['handle'] != handle:
            raise ValueError('Capture guard completion identity differs')
        raw = base64.b64decode(record.pop('data'), validate=True)
        if hashlib.sha256(raw).hexdigest() != record['sha256']:
            raise ValueError('PFCP observation content hash differs')
        blob = self.store.blob(raw)
        wire = decode_pfcp(raw)
        record['cleanup'] = self.upf_python(observed['pods']['upf'], CAPTURE_REMOVE,
            {'capture_id': handle['capture_id'], 'sha256': record['sha256']})
        evidence = private_record(self.store, 'r3-native-pfcp-wire-evidence-v1',
            {'blob_ref': blob, 'capture': record, 'messages': wire, 'observed_at': now()}, [observed['generation']['ref'], blob])
        return wire, evidence

    def await_pfcp(self, observed, handle, predicate):
        """Wait for actual accepted control-plane evidence, not a sleep guess."""
        import base64
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            snapshot = self.upf_python(observed['pods']['upf'], CAPTURE_PEEK, {'capture_id': handle['capture_id']})
            try:
                messages = decode_pfcp(base64.b64decode(snapshot['data'], validate=True))
            except ValueError:
                # A live pcap writer can be midway through the next frame.
                messages = []
            if predicate(messages):return
            time.sleep(.1)
        raise RuntimeError('Accepted PFCP change was not observed before the bounded observation deadline')

    def apply(self, binding_ref, binding, gbr_kbps, mbr_kbps, window, owner_ref, callback, before_write=None):
        require_window(window)
        if type(gbr_kbps) is not int or type(mbr_kbps) is not int or not 0 < gbr_kbps <= mbr_kbps <= self.profile['sharedCapacityKbps']:
            raise ValueError('Use exact whole-kbps rates within the adopted native capacity')
        before = self.observe();session = self.session(before, binding['sm_context_urn'])
        if session['session_ref'] != binding['session_ref'] or session['body']['Supi'] != binding['supi'] or session['body']['PDUAddress'] != binding['ue_ipv4']:
            raise ValueError('The exact current PDU context differs from this business binding')
        if before['observation']['content']['headroom_kbps'] < max(gbr_kbps, 1):
            raise ValueError('The actual native shared budget has insufficient headroom')
        with closing(self.store.connect()) as db:
            unresolved = db.execute("SELECT 1 FROM native_attempts WHERE binding_ref=? AND stage NOT IN ('withdrawn','rejected')", (binding_ref,)).fetchone()
        if unresolved:
            raise ValueError('This binding has an existing or unresolved native application attempt')
        capture = self.capture_start(before)
        af_app_id = 'r3-' + uuid4().hex
        body = self.media_request(session, gbr_kbps, mbr_kbps, af_app_id, callback)
        intent = private_record(self.store, 'r3-native-application-attempt-v1', {'binding_ref': binding_ref,
            'binding': binding, 'owner_ref': owner_ref, 'generation_ref': before['generation']['ref'],
            'before_observation_ref': before['observation']['ref'],
            'request': body, 'af_app_id': af_app_id, 'started_at': now()}, [owner_ref, binding_ref, session['evidence_ref']])
        with closing(self.store.connect()) as db:
            db.execute('INSERT INTO native_attempts VALUES(?,?,?,NULL,?,NULL)', (intent['ref'], binding_ref, binding['service_id'], 'prepared'));db.commit()
        response, uri, write_started = None, None, False
        try:
            require_window(window)
            if before_write:
                before_write()
            base = 'http://' + before['services']['pcf']['spec']['clusterIP'] + ':8080'
            write_started = True
            response = self.api(base + AUTH_PATH, 'POST', body)
            response_record = private_record(self.store, 'r3-native-pcf-create-response-v1',
                {'attempt_ref': intent['ref'], 'response': response, 'observed_at': now()}, [intent['ref']])
            if response['status'] != 201:
                if response['status'] in (400, 401, 403, 404, 405, 409, 422):
                    with closing(self.store.connect()) as db:
                        db.execute("UPDATE native_attempts SET stage='rejected' WHERE attempt_ref=?", (intent['ref'],));db.commit()
                raise ValueError('PCF did not create the owned application session')
            path = urllib.parse.urlsplit(response['location'] or '').path
            if not path.startswith(AUTH_PATH + '/') or not re.fullmatch(r'[A-Za-z0-9_.:-]+', path.removeprefix(AUTH_PATH + '/')):
                raise RuntimeError('PCF created an application but its exact resource path is unknown')
            uri = base + path
            with closing(self.store.connect()) as db:
                db.execute("UPDATE native_attempts SET uri=?,stage='posted' WHERE attempt_ref=?", (uri, intent['ref']));db.commit()
            self.await_pfcp(before, capture, lambda messages: any(m['type'] == 52 and m['accepted']
                and any((q['gbr']['dl_kbps'] if q['gbr'] else 0) == gbr_kbps and q['mbr'] and q['mbr']['dl_kbps'] == mbr_kbps
                    and any(p['ue_ipv4'] == binding['ue_ipv4'] and q['qer_id'] in p['qer_ids'] for p in m['pdrs'])
                    for q in m['qers']) for m in messages))
        except Exception:
            if not write_started:
                with closing(self.store.connect()) as db:
                    db.execute("UPDATE native_attempts SET stage='rejected' WHERE attempt_ref=?", (intent['ref'],));db.commit()
            raise
        finally:
            wire, wire_record = self.capture_stop(before, capture)
        after = self.observe()
        current_session = self.session(after, binding['sm_context_urn'])
        if after['generation']['ref'] != before['generation']['ref'] or current_session['session_ref'] != session['session_ref']:
            raise RuntimeError('Backend/session generation changed during native policy application')
        context = self.api(uri)
        if context['status'] != 200 or context['body']['ascReqData'].get('afAppId') != af_app_id:
            raise RuntimeError('Owned PCF application could not be queried authoritatively')
        matching = []
        for message in wire:
            if message['type'] != 52 or not message['accepted']:
                continue
            for item in message['qers']:
                qers_gbr = item['gbr']['dl_kbps'] if item['gbr'] else 0
                if qers_gbr != gbr_kbps or not item['mbr'] or item['mbr']['dl_kbps'] != mbr_kbps:
                    continue
                pdrs = [p for p in message['pdrs'] if item['qer_id'] in p['qer_ids'] and p['ue_ipv4'] == binding['ue_ipv4']]
                if len(pdrs) == 2:
                    matching.append({'seid': message['seid'], 'qer': item, 'pdrs': pdrs, 'sequence': message['sequence']})
        if len(matching) != 1:
            raise RuntimeError('Accepted PFCP PDR/QER evidence does not uniquely match this exact session/rate')
        applied = matching[0]
        if {p['source_interface'] for p in applied['pdrs']} != {0, 1} or any(
            p['flow_descriptions'] != ['permit out ip from 192.168.244.128 to assigned'] for p in applied['pdrs']):
            raise RuntimeError('Actual PDR matching range differs from the registered native selector')
        old_ids = {c['class_id'] for c in before['classes']}
        candidates = [c for c in after['classes'] if c['class_id'] not in old_ids and c['parent'] == '1:' + format(applied['seid'], 'x')
            and c['rate_kbps'] == max(gbr_kbps, 1) and c['ceil_kbps'] == mbr_kbps]
        if len(candidates) != 1:
            raise RuntimeError('Actual new native queue does not uniquely match the accepted PDR/QER')
        policy = private_record(self.store, 'r3-native-installed-policy-v1', {'attempt_ref': intent['ref'],
            'binding_ref': binding_ref, 'binding': binding, 'owner_ref': owner_ref, 'generation_ref': before['generation']['ref'],
            'pcf_uri': uri, 'pcf_request': body, 'pcf_context': context, 'wire': applied, 'class': candidates[0],
            'gbr_kbps': gbr_kbps, 'mbr_kbps': mbr_kbps, 'before_observation_ref': before['observation']['ref'],
            'after_observation_ref': after['observation']['ref'], 'observed_at': now()},
            [intent['ref'], response_record['ref'], wire_record['ref'], before['observation']['ref'], after['observation']['ref'], current_session['evidence_ref']])
        with closing(self.store.connect()) as db:
            db.execute("UPDATE native_attempts SET stage='installed',policy_ref=? WHERE attempt_ref=?", (policy['ref'], intent['ref']));db.commit()
        return policy

    def query(self, policy_ref):
        policy = self.store.get(policy_ref, 'r3-native-installed-policy-v1')['content']
        observed = self.observe();session = self.session(observed, policy['binding']['sm_context_urn'])
        if observed['generation']['ref'] != policy['generation_ref'] or session['session_ref'] != policy['binding']['session_ref']:
            raise ValueError('Policy belongs to another backend/session generation')
        context = self.api(policy['pcf_uri'])
        classes = [c for c in observed['classes'] if c['class_id'] == policy['class']['class_id']]
        present = context['status'] == 200 and context['body']['ascReqData'].get('afAppId') == policy['pcf_request']['ascReqData']['afAppId']
        state = 'installed' if present and classes == [policy['class']] else 'absent' if context['status'] == 404 and not classes else 'partial' if context['status'] in (200, 404) else 'unknown'
        return private_record(self.store, 'r3-native-policy-observation-v1', {'policy_ref': policy_ref, 'state': state,
            'pcf_response': context, 'actual_classes': classes, 'backend_observation_ref': observed['observation']['ref'],
            'session_evidence_ref': session['evidence_ref'], 'observed_at': now()}, [policy_ref, observed['observation']['ref'], session['evidence_ref']])

    def withdraw(self, policy_ref, window, before_write=None):
        require_window(window)
        policy = self.store.get(policy_ref, 'r3-native-installed-policy-v1')['content']
        verified = self.query(policy_ref)
        if verified['content']['state'] != 'installed':
            raise ValueError('Cannot withdraw an unknown, partial or changed native policy')
        before = self.observe()
        capture = self.capture_start(before)
        try:
            require_window(window)
            if before_write:
                before_write()
            response = self.api(policy['pcf_uri'] + '/delete', 'POST', {})
            if response['status'] != 204:
                raise RuntimeError('PCF withdrawal did not complete')
            required = {p['pdr_id'] for p in policy['wire']['pdrs']}
            self.await_pfcp(before, capture, lambda messages: required <= {p for m in messages
                if m['type'] == 52 and m['accepted'] and m['seid'] == policy['wire']['seid'] for p in m['removed_pdr_ids']})
        finally:
            wire, evidence = self.capture_stop(before, capture)
        after = self.observe()
        post = self.query(policy_ref)
        removals = [m for m in wire if m['type'] == 52 and m['accepted'] and m['seid'] == policy['wire']['seid']]
        removed_pdrs = {p for m in removals for p in m['removed_pdr_ids']}
        required_pdrs = {p['pdr_id'] for p in policy['wire']['pdrs']}
        # The deployed SMF deletes both PDR references and the UPF retires the
        # unreferenced flow/queue. It does not emit an explicit Remove-QER IE.
        removed = bool(required_pdrs) and required_pdrs <= removed_pdrs
        released = before['observation']['content']['committed_kbps'] - after['observation']['content']['committed_kbps']
        if not removed or post['content']['state'] != 'absent' or released != max(policy['gbr_kbps'], 1):
            raise RuntimeError('PCF/PFCP/native queue absence and budget release were not all verified')
        with closing(self.store.connect()) as db:
            db.execute("UPDATE native_attempts SET stage='withdrawn' WHERE policy_ref=?", (policy_ref,));db.commit()
        return private_record(self.store, 'r3-native-policy-withdrawal-v1', {'policy_ref': policy_ref, 'state': 'absent',
            'response': response, 'released_kbps': released, 'post_observation_ref': post['ref'], 'observed_at': now()},
            [policy_ref, evidence['ref'], post['ref'], before['observation']['ref'], after['observation']['ref']])

    def withdraw_attempt(self, attempt_ref, window):
        """Remove only a known owned PCF URI after an incomplete installation.

        An unknown POST outcome without a resource URI is not retried or guessed.
        The recovery must restore the exact observed native class configuration
        and receive an accepted PFCP removal, not merely a successful HTTP code.
        """
        require_window(window)
        attempt = self.store.get(attempt_ref, 'r3-native-application-attempt-v1')['content']
        with closing(self.store.connect()) as db:
            row = db.execute('SELECT uri,stage,policy_ref FROM native_attempts WHERE attempt_ref=?', (attempt_ref,)).fetchone()
        if not row or row[0] is None or row[1] not in ('posted', 'installed'):
            raise ValueError('No exact owned PCF resource is known; reconcile the original attempt without replay')
        if row[2] is not None:
            return self.withdraw(row[2], window)
        before = self.observe()
        session = self.session(before, attempt['binding']['sm_context_urn'])
        if before['generation']['ref'] != attempt['generation_ref'] or session['session_ref'] != attempt['binding']['session_ref']:
            raise ValueError('Recovery backend/session generation differs from the owned attempt')
        context = self.api(row[0])
        if context['status'] != 200 or context['body']['ascReqData'].get('afAppId') != attempt['af_app_id']:
            raise ValueError('Recovery PCF resource ownership could not be established')
        capture = self.capture_start(before)
        try:
            require_window(window)
            response = self.api(row[0] + '/delete', 'POST', {})
            if response['status'] != 204:
                raise RuntimeError('Owned pending PCF resource withdrawal failed')
            self.await_pfcp(before, capture, lambda messages: any(m['type'] == 52 and m['accepted']
                and (m['removed_pdr_ids'] or m['removed_qer_ids']) for m in messages))
        finally:
            wire, evidence = self.capture_stop(before, capture)
        after = self.observe()
        baseline = self.store.get(attempt['before_observation_ref'])['content']['classes']
        accepted = [m for m in wire if m['type'] == 52 and m['accepted'] and (m['removed_qer_ids'] or m['removed_pdr_ids'])]
        absent = self.api(row[0])['status'] == 404
        canonical = lambda rows: sorted(rows, key=lambda item: item['class_id'])
        if after['generation']['ref'] != attempt['generation_ref'] or not absent or not accepted or canonical(after['classes']) != canonical(baseline):
            raise RuntimeError('Pending policy recovery did not prove PCF/PFCP/queue baseline restoration')
        with closing(self.store.connect()) as db:
            db.execute("UPDATE native_attempts SET stage='withdrawn' WHERE attempt_ref=?", (attempt_ref,));db.commit()
        return private_record(self.store, 'r3-native-pending-attempt-withdrawal-v1', {'attempt_ref': attempt_ref,
            'pcf_uri': row[0], 'state': 'absent', 'native_class_baseline_restored': True, 'observed_at': now()},
            [attempt_ref, evidence['ref'], after['observation']['ref']])
