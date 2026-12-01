"""Loopback native QoS function worker using the adopted core without restarts."""
import argparse
import json
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from services.cnf_functions.assure.assure_function import AssureEngine, AssureFunction
from services.cnf_functions.assure.assure_profile import register
from services.cnf_functions.common.function_host import private_record, worker_identity
from services.cnf_functions.common.function_instance import RecordStore, exact, now
from services.cnf_functions.common.function_json import parse_json, read_json
from services.cnf_functions.common.function_mutations import MutatingFunctionInstance
from services.cnf_functions.assure.native_qos_backend import NativeBackend

ROOT = Path(__file__).resolve().parents[3]


def initialize(state, instance_id, settings, qualification_roots):
    state = Path(state)
    if (state / 'instance.json').exists():raise ValueError('Instance already exists; retain its state and receipts')
    exact(settings, {'version', 'control_port', 'callback_address', 'callback_port'})
    if settings['version'] != 'r3-native-assure-settings-v1' or settings['callback_address'] != '192.168.244.128':
        raise ValueError('Unknown native instance settings')
    for name in ('control_port', 'callback_port'):
        if type(settings[name]) is not int or not 1024 <= settings[name] <= 65535:
            raise ValueError('Use explicit unprivileged ports')
    if not qualification_roots:raise ValueError('Native backend qualification evidence is required')
    store = RecordStore(state);qualifications, baseline = [], None
    for directory in qualification_roots:
        directory = Path(directory).resolve()
        expected = Path.home() / '.work/r3-functions/assure/qualification'
        if directory.parent != expected.resolve():raise ValueError('Qualification is outside the owned evidence namespace')
        summary = read_json(directory / 'summary.json');before = read_json(directory / 'before.json')
        if not summary['passed'] or not summary['core_identity_unchanged'] or not summary['native_class_baseline_restored'] or summary['remaining_attempts']:
            raise ValueError('Qualification has not completed safely')
        source = RecordStore(directory / 'state')
        with closing(source.connect()) as db:
            for (encoded,) in db.execute('SELECT body FROM records'):
                record = json.loads(encoded)
                if record.get('version') == 'r3-function-blob-v1':store.blob(source.read_blob(record['ref'], 8 * 1024 * 1024))
                store.put(record)
        qualification = private_record(store, 'r3-native-backend-qualification-evidence-v1', {
            'summary': summary, 'run_root': str(directory), 'terminal': read_json(directory / 'terminal.json'),
            'scope': 'Backend qualification, not a full public assure-interface or user SLA claim'})
        qualifications.append(qualification['ref'])
        baseline = before
    native = NativeBackend(store, ROOT);observed = native.observe()
    canonical = lambda rows: sorted(rows, key=lambda c: c['class_id'])
    if observed['generation']['ref'] != baseline['generation']['ref'] or canonical(observed['classes']) != canonical(baseline['classes']):
        raise ValueError('Current native baseline differs from the cleaned qualified generation')
    foundation = private_record(store, 'r3-native-assure-foundation-v1', {
        'generation_ref': observed['generation']['ref'], 'classes': observed['classes'],
        'qualification_refs': sorted(qualifications), 'observation_ref': observed['observation']['ref']},
        [*sorted(qualifications), observed['observation']['ref']])
    images = {kind: carrier['containers'] for kind, carrier in observed['generation']['content']['carriers'].items()}
    profile = register(store, qualifications, images)
    bindings = [{'type': 'kubernetes', 'api_version': 'v1', 'kind': 'Pod', 'name': p['metadata']['name'],
                 'uid': p['metadata']['uid'], 'namespace': p['metadata']['namespace']} for _, p in sorted(observed['pods'].items())]
    backend = private_record(store, 'r3-native-assure-backend-v1', {
        'runtime_bindings': bindings, 'implementation_ref': profile['implementation_ref'],
        'generation_ref': observed['generation']['ref'], 'observed_at': observed['observation']['content']['observed_at'],
        'evidence_refs': [observed['observation']['ref'], foundation['ref']]})
    descriptor = {'version': 'r3-native-assure-instance-v1', 'instance_id': instance_id,
        'settings': settings, 'qualification_refs': sorted(qualifications), 'control_images': images,
        'profile_ref': profile['ref'], 'backend_ref': backend['ref'], 'foundation_ref': foundation['ref']}
    with (state / 'instance.json').open('x', encoding='utf-8') as stream:json.dump(descriptor, stream, indent=2)
    return descriptor


def load(state):
    store = RecordStore(state);descriptor = read_json(Path(state) / 'instance.json')
    profile = register(store, descriptor['qualification_refs'], descriptor['control_images'])
    if profile['ref'] != descriptor['profile_ref']:raise ValueError('Source changed; retain this instance and deploy a new immutable revision')
    backend = NativeBackend(store, ROOT)
    settings = descriptor['settings']
    engine = AssureEngine(store, backend, profile, descriptor['backend_ref'], descriptor['foundation_ref'],
        'http://' + settings['callback_address'] + ':' + str(settings['callback_port']) + '/native-events')
    return store, descriptor, profile, engine


def current(engine, binding_ref, service_id):
    with engine.lock:
        observed = engine.observe();inventory = engine.inventory(observed)
        binding, session = engine.binding(binding_ref, service_id, observed)
        head = engine.head(binding_ref)
        selector = private_record(engine.store, 'r3-native-assure-selector-v1', {
            'mode': 'source_to_session_downlink', 'session_ref': binding['session_ref'],
            'sm_context_urn': binding['sm_context_urn'], 'source_ipv4': '192.168.244.128', 'protocol': 'ip',
            'direction': 'downlink', 'backend_generation_ref': engine.generation_ref},
            [binding_ref, session['evidence_ref']])
        state = engine.store.put({'state': 'present' if head else 'absent',
            'configuration_ref': engine.store.get(head[0])['configuration_ref'] if head else None,
            'runtime_identity_ref': engine.generation_ref, 'observed_at': now(), 'evidence_refs': [inventory['ref']]})
        return {'binding_ref': binding_ref, 'binding': binding, 'selector': selector,
                'state': state, 'inventory': inventory, 'expected_policy_refs': [head[0]] if head else [],
                'backend_ref': engine.backend_ref, 'backend': engine.projection,
                'capacity': observed['observation'], 'session_evidence_ref': session['evidence_ref']}


def serve(state):
    import fcntl
    store, descriptor, profile, engine = load(state)
    settings = descriptor['settings'];implementation = profile['implementation_ref']
    runtime, _ = worker_identity(store, implementation, __file__)
    instance = MutatingFunctionInstance(store, implementation, 'assure', AssureFunction(engine))
    worker_lock = (Path(state) / 'worker.lock').open('a')
    fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    def health():
        with engine.lock:
            observed = engine.observe();inventory = engine.inventory(observed)
            return {'instance': {'instance_id': descriptor['instance_id'], 'function_id': 'native-assurance',
                'implementation_ref': implementation, 'configuration_ref': profile['configuration_ref'],
                'runtime_bindings': [runtime], 'node_bindings': None, 'state': 'ready',
                'observed_at': observed['observation']['content']['observed_at'], 'evidence_refs': [inventory['ref']]},
                'backend_ref': engine.backend_ref, 'backend': engine.projection, 'profile': profile,
                'generation_ref': engine.generation_ref, 'worker_ref': runtime['worker_ref']}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):pass
        def reply(self, code, value):
            body = json.dumps(value, allow_nan=False).encode()
            self.send_response(code);self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)));self.end_headers();self.wfile.write(body)
        def do_GET(self):
            try:
                if self.path == '/healthz':self.reply(200, health())
                else:self.reply(404, {'error': 'Unknown management endpoint'})
            except (ValueError, OSError, RuntimeError, KeyError) as error:self.reply(503, {'error': str(error)})
        def do_POST(self):
            self.connection.settimeout(15)
            if self.headers.get('Origin') or self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                self.reply(403, {'error': 'Use the trusted loopback JSON channel'});return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 128 * 1024 or self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
                    raise ValueError('Invalid bounded JSON framing')
                raw = self.rfile.read(length)
                if len(raw) != length:raise ValueError('Incomplete management request')
                value = parse_json(raw)
                if self.path == '/invoke':result = instance.invoke(value)
                elif self.path == '/withdraw':result = engine.withdraw(value)
                elif self.path == '/binding':
                    exact(value, {'service_id', 'sm_context_urn', 'basis_ref'})
                    result = engine.register_binding(value['service_id'], value['sm_context_urn'], value['basis_ref'])
                elif self.path == '/state':
                    exact(value, {'binding_ref', 'service_id'})
                    result = current(engine, value['binding_ref'], value['service_id'])
                elif self.path == '/release-binding':
                    exact(value, {'binding_ref', 'service_id', 'window'})
                    result = engine.release_binding(value['binding_ref'], value['service_id'], value['window'])
                else:self.reply(404, {'error': 'Unknown management endpoint'});return
                self.reply(202 if result.get('version') == 'r3-function-task-status-v1' else 200, result)
            except (ValueError, OSError, RuntimeError, KeyError, TypeError, sqlite3.Error) as error:
                self.reply(400, {'error': str(error), 'code': type(error).__name__})

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):pass
        def do_POST(self):
            self.connection.settimeout(8)
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if self.path != '/native-events' or not 0 <= length <= 65536 or self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
                    self.send_error(400);return
                raw = self.rfile.read(length)
                if len(raw) != length:raise ValueError('Incomplete notification')
                private_record(store, 'r3-native-af-notification-v1', {'raw': raw.decode(errors='replace'),
                    'observed_at': now(), 'trusted_for_installation': False})
                self.send_response(204);self.end_headers()
            except (ValueError, OSError):self.send_error(400)

    callback = ThreadingHTTPServer((settings['callback_address'], settings['callback_port']), Callback)
    callback.daemon_threads = True
    thread = threading.Thread(target=callback.serve_forever, daemon=True);thread.start()
    control = ThreadingHTTPServer(('127.0.0.1', settings['control_port']), Handler);control.daemon_threads = True
    try:
        with (Path(state) / 'runtime.json').open('w', encoding='utf-8') as stream:json.dump(health(), stream, indent=2)
        control.serve_forever()
    finally:
        control.server_close();callback.shutdown();callback.server_close();thread.join(timeout=3);worker_lock.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__);parser.add_argument('--state', type=Path, required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init');init.add_argument('--instance-id', required=True)
    init.add_argument('--settings', type=Path, required=True);init.add_argument('--qualification', type=Path, action='append', required=True)
    commands.add_parser('serve');commands.add_parser('profiles')
    args = parser.parse_args(argv)
    if args.command == 'init':print(json.dumps(initialize(args.state, args.instance_id, read_json(args.settings), args.qualification)))
    elif args.command == 'profiles':print(json.dumps(load(args.state)[2]))
    else:serve(args.state)


if __name__ == '__main__':main()
