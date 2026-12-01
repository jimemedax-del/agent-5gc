#!/usr/bin/env python3
"""Read-only preparation or bounded qualification of the new native actuator.

Qualification is a backend experiment, not an assure-interface completion claim.
Only explicitly supplied rates/windows are used; the existing UPF is preserved.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import traceback
from uuid import uuid4
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from services.cnf_agent.runtime.experiment_window import ExperimentWindow

FILES = [
    'services/__init__.py',
    'agent/services/cnf_agent/__init__.py',
    'agent/services/cnf_agent/runtime/__init__.py',
    'agent/services/cnf_agent/runtime/experiment_window.py',
    'services/cnf_functions/__init__.py',
    'services/cnf_functions/assure/__init__.py',
    'services/cnf_functions/assure/native_pfcp.py',
    'services/cnf_functions/assure/native_qos_backend.py',
    'services/cnf_functions/common/__init__.py',
    'services/cnf_functions/common/function_host.py',
    'services/cnf_functions/common/function_instance.py',
    'services/cnf_functions/common/traffic_capture.py',
]
FILES += ['scripts/qualify-native-adapter.py', 'scripts/upf-runtime.py', 'infra/upf/native-qos-development.json']
FILES += list(json.loads((ROOT / 'infra/upf/native-qos-development.json').read_text())['fileHashesLF'])
REMOTE = r'''
import base64,hashlib,io,json,os,pathlib,subprocess,sys,zipfile
v=payload;os.umask(0o077)
root=pathlib.Path.home()/'.work/r3-functions/assure/qualification'/v['run_id']
if v['action']=='start':
 root.mkdir(parents=True,exist_ok=False)
 raw=base64.b64decode(v['archive'],validate=True);assert hashlib.sha256(raw).hexdigest()==v['release_id']
 release=pathlib.Path.home()/'.work/r3-functions/assure/releases'/v['release_id']
 with zipfile.ZipFile(io.BytesIO(raw)) as z:
  for item in z.infolist():
   p=pathlib.PurePosixPath(item.filename);assert not p.is_absolute() and '..' not in p.parts and not item.is_dir()
   target=release.joinpath(*p.parts);body=z.read(item)
   if target.exists():assert target.read_bytes()==body,'Immutable actuator source conflict'
   else:
    target.parent.mkdir(parents=True,exist_ok=True)
    with target.open('xb') as f:f.write(body)
 config={**v['configuration'],'release':str(release),'root':str(root),'run_id':v['run_id']}
 with (root/'input.json').open('x') as f:json.dump(config,f,indent=2)
 with (root/'stdout.log').open('xb') as out,(root/'stderr.log').open('xb') as err:
  process=subprocess.Popen([sys.executable,str(release/'scripts/qualify-native-adapter.py'),'--worker',str(root/'input.json')],
    stdin=subprocess.DEVNULL,stdout=out,stderr=err,start_new_session=True,close_fds=True,env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1'))
 ticks=pathlib.Path('/proc',str(process.pid),'stat').read_text().rsplit(')',1)[1].split()[19]
 handle={'pid':process.pid,'start_ticks':ticks,'root':str(root),'release':str(release),'run_id':v['run_id']}
 with (root/'handle.json').open('x') as f:json.dump(handle,f)
 print(json.dumps(handle))
else:
 handle=json.loads((root/'handle.json').read_text());terminal=root/'terminal.json'
 if terminal.exists():result={'state':'terminal',**handle,**json.loads(terminal.read_text())}
 else:
  path=pathlib.Path('/proc',str(handle['pid']),'stat')
  stat=path.read_text().rsplit(')',1)[1].split() if path.exists() else None
  result={'state':'running' if stat and stat[19]==handle['start_ticks'] and stat[0]!='Z' else 'unknown',**handle}
  if (root/'phase.json').exists():result['phase']=json.loads((root/'phase.json').read_text())
 if result['state']=='terminal':result['stderr_tail']=(root/'stderr.log').read_text()[-2200:]
 print(json.dumps(result))
'''


def save(path, value):
    with path.open('x', encoding='utf-8') as stream:json.dump(value, stream, indent=2, allow_nan=False)


def worker(path):
    from services.cnf_functions.common.function_host import private_record
    from services.cnf_functions.common.function_instance import RecordStore, now
    from services.cnf_functions.assure.native_qos_backend import NativeBackend, require_window
    config = json.loads(path.read_text());root = Path(config['root'])
    if root.resolve() != (Path.home() / '.work/r3-functions/assure/qualification' / config['run_id']).resolve():
        raise ValueError('Unexpected qualification namespace')
    store = RecordStore(root / 'state');backend = NativeBackend(store, ROOT)
    policies, cleanup, errors, measurements = [], [], [], []
    passed, server = False, None
    def phase(name):
        target = root / 'phase.json';temporary = root / 'phase.next'
        temporary.write_text(json.dumps({'phase': name, 'at': now()}));temporary.replace(target)
    def identities():
        pods = json.loads(backend.kube('-n', 'free5gc', 'get', 'pods', '-o', 'json'))['items']
        return {p['metadata']['name']: {'uid': p['metadata']['uid'], 'containers': [
            [c['containerID'], c['restartCount'], c['ready']] for c in p['status'].get('containerStatuses', [])]} for p in pods}
    try:
        require_window(config['window']);phase('read_only_preflight')
        initial = identities();before = backend.observe();discovered = backend.discover(before)
        save(root / 'initial-core.json', initial);save(root / 'before.json', before);save(root / 'sessions.json', discovered)
        if config['mode'] == 'preflight':
            passed = len(discovered['sessions']) == 2 and before['observation']['content']['headroom_kbps'] > 0
        else:
            basis = store.put({'version': 'r3-native-actuator-qualification-plan-v1', 'mode': 'observed',
                'run_id': config['run_id'], 'source_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                'rates_kbps': config['rates_kbps'], 'maximum_kbps': config['maximum_kbps'],
                'measurement_seconds': config['measurement_seconds'], 'window': config['window'],
                'maximum_only_targets': config.get('maximum_only', False),
                'purpose': 'Explicit native actuator experiment; not user SLA or full Agent qualification', 'started_at': now()})
            class Callback(BaseHTTPRequestHandler):
                def log_message(self, *args):pass
                def do_POST(self):
                    self.connection.settimeout(8)
                    length = int(self.headers.get('Content-Length', '0'))
                    if self.path != '/native-events' or not 0 <= length <= 65536:
                        self.send_error(400);return
                    private_record(store, 'r3-native-af-notification-v1', {'raw': self.rfile.read(length).decode(errors='replace'), 'observed_at': now()})
                    self.send_response(204);self.end_headers()
            server = ThreadingHTTPServer(('192.168.244.128', config['callback_port']), Callback)
            server.daemon_threads = True
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cases = []
            for index, (slot, deployment, supi, port) in enumerate([
                ('ue1', 'ueransim-ue', 'imsi-208930000000001', 31601), ('ue2', 'cnf-a-ue2', 'imsi-208930000000002', 31602)]):
                sessions = [s for s in discovered['sessions'] if s['body']['Supi'] == supi]
                if len(sessions) != 1:raise ValueError('Exact active SMF resource for test UE is missing/ambiguous')
                session = sessions[0]
                addresses = json.loads(backend.kube('-n', 'free5gc', 'exec', 'deploy/' + deployment, '--', 'ip', '-j', '-4', 'addr', 'show', 'uesimtun0'))
                if addresses[0]['addr_info'][0]['local'] != session['body']['PDUAddress']:
                    raise ValueError('UE tunnel address differs from the authoritative SMF context')
                binding = private_record(store, 'r3-native-business-binding-v1', {'service_id': 'native-qual-' + config['run_id'] + '-' + slot,
                    'session_ref': session['session_ref'], 'sm_context_urn': session['sm_context_urn'], 'supi': supi,
                    'ue_ipv4': session['body']['PDUAddress'], 'owner_evidence_ref': basis['ref']}, [session['evidence_ref'], basis['ref']])
                phase('install_' + slot)
                policy = backend.apply(binding['ref'], binding['content'], config['rates_kbps'][index], config['maximum_kbps'],
                    config['window'], basis['ref'], 'http://192.168.244.128:' + str(config['callback_port']) + '/native-events')
                policies.append(policy);save(root / ('policy-' + slot + '.json'), policy)
                observed = backend.query(policy['ref']);save(root / ('query-' + slot + '.json'), observed)
                if observed['content']['state'] != 'installed':raise RuntimeError('New native policy could not be queried as installed')
                wire = policy['content']['wire']['qer']
                if wire['mbr']['ul_kbps'] or wire['gbr'] and wire['gbr']['ul_kbps']:
                    raise RuntimeError('Downlink-only serializer unexpectedly imposed an uplink rate')
                cases.append({'slot': slot, 'deployment': deployment, 'supi': supi, 'port': port,
                              'session': session, 'minimum_kbps': None if config.get('maximum_only') else config['rates_kbps'][index]})
            phase('two_ue_received_payload_measurement')
            def measure(case):
                started = now()
                value = json.loads(backend.kube('-n', 'free5gc', 'exec', 'deploy/' + case['deployment'], '--',
                    'iperf3', '-c', '192.168.244.128', '-p', str(case['port']), '-B', case['session']['body']['PDUAddress'],
                    '-R', '-t', str(config['measurement_seconds']), '-b', '20M', '-J', '--connect-timeout', '3000',
                    timeout=config['measurement_seconds'] + 20))
                if value.get('error') or value['start']['test_start']['omit'] != 0 or value['start']['test_start']['reverse'] != 1:
                    raise RuntimeError('Native qualification receiver acquisition failed')
                received = value['end']['sum_received']
                if received['seconds'] <= 0 or received['bytes'] <= 0:raise ValueError('No complete receiver window')
                mbps = received['bytes'] * 8 / received['seconds'] / 1000000
                return {'slot': case['slot'], 'started_at': started, 'ended_at': now(), 'iperf': value,
                    'minimum_target_mbps': case['minimum_kbps'] / 1000 if case['minimum_kbps'] is not None else None,
                    'maximum_target_mbps': config['maximum_kbps'] / 1000,
                    'received_mbps': mbps, 'passed': (case['minimum_kbps'] is None or case['minimum_kbps'] / 1000 <= mbps)
                                                    and mbps <= config['maximum_kbps'] / 1000}
            with ThreadPoolExecutor(max_workers=2) as pool:measurements = list(pool.map(measure, cases))
            save(root / 'measurements.json', measurements)
            passed = all(m['passed'] for m in measurements) and len(measurements) == 2
    except Exception as error:
        errors.append({'code': type(error).__name__, 'message': str(error), 'traceback': traceback.format_exc()})
    finally:
        phase('owned_policy_cleanup')
        with closing(store.connect()) as db:
            pending = db.execute("SELECT attempt_ref FROM native_attempts WHERE uri IS NOT NULL AND stage IN ('posted','installed') ORDER BY rowid DESC").fetchall()
        for (ref,) in pending:
            try:
                cleanup.append(backend.withdraw_attempt(ref, config['window']))
            except Exception as error:
                errors.append({'phase': 'withdraw', 'attempt_ref': ref, 'code': type(error).__name__, 'message': str(error), 'traceback': traceback.format_exc()})
        if server:server.shutdown();server.server_close()
    try:
        final = identities();after = backend.observe()
    except Exception as error:
        final, after = {}, None
        errors.append({'phase': 'final_observation', 'code': type(error).__name__, 'message': str(error)})
    with closing(store.connect()) as db:
        remaining = db.execute("SELECT attempt_ref,uri,stage FROM native_attempts WHERE stage NOT IN ('withdrawn','rejected')").fetchall()
    before_classes = sorted(before['classes'], key=lambda c: c['class_id']) if 'before' in locals() else None
    after_classes = sorted(after['classes'], key=lambda c: c['class_id']) if after else None
    preserved = initial == final if 'initial' in locals() else False
    restored = before_classes == after_classes and not remaining
    result = {'version': 'r3-native-actuator-qualification-v1', 'mode': config['mode'], 'passed': passed and not errors and preserved and restored,
        'core_identity_unchanged': preserved, 'native_class_baseline_restored': restored, 'remaining_attempts': remaining,
        'policies': [p['ref'] for p in policies], 'cleanup': cleanup, 'errors': errors,
        'backend_source_sha256': hashlib.sha256((ROOT / 'services/cnf_functions/assure/native_qos_backend.py').read_bytes()).hexdigest(),
        'parser_source_sha256': hashlib.sha256((ROOT / 'services/cnf_functions/assure/native_pfcp.py').read_bytes()).hexdigest(),
        'measurements': measurements, 'assure_interface_verified': False, 'formal_two_gates_evaluated': False, 'recorded_at': now()}
    save(root / 'after.json', after);save(root / 'summary.json', result)
    with zipfile.ZipFile(root / 'evidence.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for item in sorted(root.rglob('*')):
            if item.is_file() and item.name != 'evidence.zip':archive.write(item, str(item.relative_to(root)))
    terminal = {'passed': result['passed'], 'mode': config['mode'], 'native_class_baseline_restored': restored,
        'remaining_attempts': len(remaining), 'error_summary': [e['message'] for e in errors],
        'archive': {'path': str(root / 'evidence.zip'), 'bytes': (root / 'evidence.zip').stat().st_size,
                    'sha256': hashlib.sha256((root / 'evidence.zip').read_bytes()).hexdigest()}}
    save(root / 'terminal.json', terminal)


def rpc(payload):
    value = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=8',
        '-o', 'ServerAliveCountMax=2', 'free5gc-vm-1', 'python3', '-'], input='payload=' + repr(payload) + '\n' + REMOTE,
        text=True, encoding='utf-8', capture_output=True, timeout=45,
        **({'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}))
    if value.returncode:raise RuntimeError('Reconcile the same native qualification job: ' + value.stderr[-2400:])
    return json.loads(value.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker', type=Path)
    parser.add_argument('--action', choices=['preflight', 'qualify', 'status'])
    parser.add_argument('--run-id')
    parser.add_argument('--gbr-kbps', type=int, nargs=2)
    parser.add_argument('--mbr-kbps', type=int)
    parser.add_argument('--measurement-seconds', type=int)
    parser.add_argument('--maximum-only', action='store_true', help='Only the maximum is an experiment target; declared GBR is backend allocation cost')
    parser.add_argument('--callback-port', type=int, default=18784)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    if args.worker:
        worker(args.worker);return
    if not args.action or not args.out or args.out.exists():raise ValueError('Use an action and new evidence output')
    run_id = args.run_id or uuid4().hex
    if not re.fullmatch('[a-f0-9]{32}', run_id):raise ValueError('Use an exact unique run identity')
    if args.action == 'status':
        value = rpc({'action': 'status', 'run_id': run_id});save(args.out, value);print(json.dumps(value));return
    if args.action == 'qualify' and (not args.gbr_kbps or not args.mbr_kbps or not args.measurement_seconds or not 1 <= args.measurement_seconds <= 30):
        raise ValueError('Qualification needs two explicit GBR values, an MBR and bounded measurement seconds')
    if args.maximum_only and args.gbr_kbps != [args.mbr_kbps, args.mbr_kbps]:
        raise ValueError('Maximum-only qualification must declare this backend\'s actual reservation cost explicitly')
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(set(FILES)):
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0));entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, (ROOT / name).read_bytes().replace(b'\r\n', b'\n'))
    raw = stream.getvalue()
    with ExperimentWindow() as window:
        handle = rpc({'action': 'start', 'run_id': run_id, 'archive': __import__('base64').b64encode(raw).decode(),
            'release_id': hashlib.sha256(raw).hexdigest(), 'configuration': {'mode': args.action, 'window': window.evidence,
            'rates_kbps': args.gbr_kbps, 'maximum_kbps': args.mbr_kbps, 'measurement_seconds': args.measurement_seconds,
            'maximum_only': args.maximum_only, 'callback_port': args.callback_port}})
        save(args.out.with_name(args.out.stem + '-handle.json'), handle)
        deadline = time.monotonic() + 480
        while True:
            value = rpc({'action': 'status', 'run_id': run_id})
            if value['state'] == 'terminal':break
            if value['state'] == 'unknown' or time.monotonic() > deadline:
                raise RuntimeError('Reconcile the original native job; do not start another mutation')
            time.sleep(2)
        save(args.out, value)
    print(json.dumps(value))
    if not value['passed']:raise SystemExit(1)


if __name__ == '__main__':main()
