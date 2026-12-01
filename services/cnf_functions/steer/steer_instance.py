"""Standalone steering worker: controlled configuration and actual HTTP data plane."""
import argparse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from urllib.parse import parse_qs, urlsplit

from services.cnf_functions.common.function_host import private_record, worker_identity
from services.cnf_functions.common.function_instance import RecordStore, exact, now
from services.cnf_functions.common.function_mutations import MutatingFunctionInstance
from services.cnf_functions.steer.http_steering import SteeringEngine, data_server
from services.cnf_functions.common.function_json import parse_json, read_json
from services.cnf_functions.steer.steer_function import SteerFunction
from services.cnf_functions.steer.steer_profile import register


def initialize(state, instance_id, config):
    state = Path(state)
    if (state / 'instance.json').exists():
        raise ValueError('Instance already exists; keep its identity and evidence')
    exact(config, {'version', 'data_address', 'data_port', 'control_port', 'allowed_networks',
                   'allowed_ports', 'max_body_bytes'})
    if config['version'] != 'r3-http-steer-instance-settings-v1':
        raise ValueError('Unknown steering instance settings')
    for key in ['data_port', 'control_port']:
        if type(config[key]) is not int or not 1024 <= config[key] <= 65535:
            raise ValueError('Use explicit unprivileged service ports')
    store = RecordStore(state)
    profiles = register(store, config['max_body_bytes'])
    descriptor = {'version': 'r3-http-steer-instance-v1', 'instance_id': instance_id,
                  'settings': config, 'profile_refs': {kind: p['ref'] for kind, p in profiles.items()}}
    with (state / 'instance.json').open('x', encoding='utf-8') as stream:
        json.dump(descriptor, stream, indent=2)
    return descriptor


def load(state):
    store = RecordStore(state)
    descriptor = read_json(Path(state) / 'instance.json')
    profiles = register(store, descriptor['settings']['max_body_bytes'])
    if descriptor['profile_refs'] != {k: p['ref'] for k, p in profiles.items()}:
        raise ValueError('Steering source changed; deploy a new immutable revision')
    return store, descriptor, profiles


def serve(state):
    store, descriptor, profiles = load(state)
    settings = descriptor['settings']
    implementation = next(iter(profiles.values()))['implementation_ref']
    runtime, _ = worker_identity(store, implementation, __file__)
    generation = runtime['worker_ref']
    backend = private_record(store, 'r3-http-steering-backend-v1', {
        'runtime_bindings': [runtime], 'implementation_ref': implementation, 'generation_ref': generation,
        'observed_at': now(), 'data_address': settings['data_address'], 'data_port': settings['data_port']})
    engine = SteeringEngine(store, generation, settings['allowed_networks'], settings['allowed_ports'],
                            max_body_bytes=settings['max_body_bytes'])
    instance = MutatingFunctionInstance(store, implementation, 'steer', SteerFunction(engine, backend['ref']))
    data = data_server(engine, settings['data_address'], settings['data_port'])
    data_thread = threading.Thread(target=data.serve_forever, daemon=True)
    data_thread.start()
    def health():
        evidence = private_record(store, 'r3-http-steering-readiness-v1', {
            'generation_ref': generation, 'data_thread_alive': data_thread.is_alive(), 'observed_at': now()})
        return {'instance': {'instance_id': descriptor['instance_id'], 'function_id': 'business-steering',
            'implementation_ref': implementation, 'configuration_ref': None, 'runtime_bindings': [runtime],
            'node_bindings': None, 'state': 'ready' if data_thread.is_alive() else 'not_ready',
            'observed_at': evidence['content']['observed_at'], 'evidence_refs': [evidence['ref']]},
            'backend_ref': backend['ref'], 'generation_ref': generation, 'profiles': profiles,
            'data_address': settings['data_address'], 'data_port': settings['data_port']}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def reply(self, code, value):
            body = json.dumps(value, allow_nan=False).encode()
            self.send_response(code);self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)));self.end_headers();self.wfile.write(body)
        def do_GET(self):
            parsed = urlsplit(self.path)
            if parsed.path == '/healthz':
                self.reply(200, health())
            elif parsed.path == '/route':
                values = parse_qs(parsed.query)
                if set(values) != {'binding_ref'} or len(values['binding_ref']) != 1:
                    self.reply(400, {'error': 'One binding reference is required'});return
                route = engine.current(values['binding_ref'][0])
                self.reply(200, {'route': route, 'generation_ref': generation, 'observed_at': now()})
            elif parsed.path.startswith('/events/'):
                event_id = parsed.path.split('/')[-1]
                with closing(store.connect()) as db:
                    row = db.execute('SELECT event_ref FROM steering_events WHERE event_id=?', (event_id,)).fetchone()
                self.reply(200, store.get(row[0])) if row else self.reply(404, {'error': 'No recorded event'})
            else:
                self.reply(404, {'error': 'Unknown instance endpoint'})
        def do_POST(self):
            self.connection.settimeout(15)
            if self.path != '/invoke' or self.headers.get('Origin') or self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                self.reply(403, {'error': 'Use the loopback operator JSON channel'});return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 128 * 1024 or self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
                    raise ValueError('Invalid request framing or size')
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError('Incomplete request')
                request = parse_json(raw)
                if not data_thread.is_alive():
                    raise ValueError('Data-plane listener is unavailable')
                value = instance.invoke(request)
                self.reply(202 if value['version'] == 'r3-function-task-status-v1' else 200, value)
            except (ValueError, OSError) as error:
                self.reply(400, {'error': str(error)})

    control = ThreadingHTTPServer(('127.0.0.1', settings['control_port']), Handler)
    control.daemon_threads = True
    with (Path(state) / 'runtime.json').open('w', encoding='utf-8') as stream:
        json.dump(health(), stream, indent=2)
    try:
        control.serve_forever()
    finally:
        control.server_close();data.shutdown();data.server_close();data_thread.join(timeout=3)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init')
    init.add_argument('--instance-id', required=True)
    init.add_argument('--settings', type=Path, required=True)
    commands.add_parser('serve')
    commands.add_parser('profiles')
    args = parser.parse_args(argv)
    if args.command == 'init':
        print(json.dumps(initialize(args.state, args.instance_id, read_json(args.settings))))
    elif args.command == 'profiles':
        print(json.dumps(load(args.state)[2]))
    else:
        serve(args.state)


if __name__ == '__main__':
    main()
