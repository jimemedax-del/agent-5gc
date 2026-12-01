"""Deployable identifier worker and loopback JSON interface; standard library only."""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import sys

from services.cnf_functions.common.function_instance import FunctionInstance, PROFILE, RecordStore, exact, now
from services.cnf_functions.identify.identify_function import IdentifyFunction
from services.cnf_functions.identify.identify_profile import register

MAX_REQUEST_BYTES = 128 * 1024


def read_json(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate JSON key')
            result[key] = value
        return result
    return json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Non-finite JSON number')))


def emit(path, value):
    encoded = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
    if path is None:
        print(encoded)
    else:
        with Path(path).open('x', encoding='utf-8') as stream:
            stream.write(encoded + '\n')


def initialize(directory, instance_id):
    if not re.fullmatch('[a-z][a-z0-9-]{0,62}', instance_id):
        raise ValueError('Invalid logical instance identifier')
    directory = Path(directory)
    if (directory / 'instance.json').exists():
        raise ValueError('Instance already exists; inspect it instead of replacing its identity')
    store = RecordStore(directory)
    profile = register(store)
    descriptor = {'version': 'r3-identify-instance-config-v1', 'instance_id': instance_id,
                  'function_id': 'traffic-identification', 'profile_ref': profile['ref']}
    with (directory / 'instance.json').open('x', encoding='utf-8') as stream:
        json.dump(descriptor, stream, indent=2)
    return descriptor


def load(directory):
    store = RecordStore(directory)
    descriptor = read_json(Path(directory) / 'instance.json')
    exact(descriptor, {'version', 'instance_id', 'function_id', 'profile_ref'})
    if descriptor['version'] != 'r3-identify-instance-config-v1':
        raise ValueError('Unknown instance descriptor version')
    profile = register(store)
    if profile['ref'] != descriptor['profile_ref']:
        raise ValueError('Instance source/configuration changed; deploy a new immutable instance version')
    return store, descriptor, profile


def health(store, descriptor, profile):
    machine = Path('/etc/machine-id')
    host = store.put({'version': 'r3-function-host-evidence-v1', 'hostname': socket.gethostname(),
        'machine_id_sha256': hashlib.sha256(machine.read_bytes()).hexdigest() if machine.is_file() else None})
    release = store.get(profile['implementation_ref'])
    worker = store.put({'version': 'r3-identify-worker-evidence-v1', 'host_ref': host['ref'],
        'pid': os.getpid(), 'executable': sys.executable, 'entry': str(Path(__file__).resolve()),
        'process_start_ticks': Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]
                               if Path('/proc/self/stat').is_file() else None,
        'implementation_ref': release['ref'], 'recorded_at': now()})
    return {'instance_id': descriptor['instance_id'], 'function_id': descriptor['function_id'],
        'implementation_ref': profile['implementation_ref'], 'configuration_ref': profile['configuration_ref'],
        'runtime_bindings': [{'type': 'host_worker', 'host_ref': host['ref'],
            'worker_ref': worker['ref'], 'release_ref': release['ref']}],
        'node_bindings': None, 'state': 'ready', 'observed_at': now(), 'evidence_refs': [worker['ref']]}


def serve(directory, port):
    store, descriptor, profile = load(directory)
    instance = FunctionInstance(store, profile['implementation_ref'], 'identify', IdentifyFunction())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, value):
            body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == '/healthz':
                self.reply(200, health(store, descriptor, profile))
            elif self.path == '/profile':
                self.reply(200, profile)
            else:
                self.reply(404, {'error': 'Unknown instance resource'})

        def do_POST(self):
            self.connection.settimeout(15)
            if self.path != '/invoke':
                self.reply(404, {'error': 'Unknown function endpoint'})
                return
            if self.headers.get('Origin') or self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                self.reply(403, {'error': 'Only the operator JSON channel is accepted'})
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= MAX_REQUEST_BYTES or self.headers.get('Transfer-Encoding'):
                    raise ValueError('Invalid request framing or size')
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError('Incomplete JSON request')
                # HTTP and CLI use the same strict duplicate-key JSON decoding.
                def unique(pairs):
                    value = {}
                    for key, item in pairs:
                        if key in value:
                            raise ValueError('Duplicate JSON key')
                        value[key] = item
                    return value
                request = json.loads(raw, object_pairs_hook=unique,
                    parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Non-finite JSON number')))
                result = instance.invoke(request)
                self.reply(202 if result['version'] == 'r3-function-task-status-v1' else 200, result)
            except (ValueError, OSError) as error:
                self.reply(400, {'error': str(error)})

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    finally:
        server.server_close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    create = commands.add_parser('init')
    create.add_argument('--instance-id', required=True)
    commands.add_parser('profile')
    capture = commands.add_parser('import-capture')
    capture.add_argument('--pcap', type=Path, required=True)
    capture.add_argument('--point', type=Path, required=True)
    capture.add_argument('--collection-evidence', type=Path, required=True)
    invoke = commands.add_parser('invoke')
    invoke.add_argument('--input', type=Path, required=True)
    invoke.add_argument('--output', type=Path)
    request = commands.add_parser('request')
    request.add_argument('--task-id', required=True)
    request.add_argument('--traffic-ref', action='append', required=True)
    request.add_argument('--output', type=Path, required=True)
    run = commands.add_parser('serve')
    run.add_argument('--port', type=int, default=8771)
    args = parser.parse_args(argv)
    if args.command == 'init':
        emit(None, initialize(args.state, args.instance_id))
        return 0
    store, descriptor, profile = load(args.state)
    if args.command == 'profile':
        emit(None, profile)
    elif args.command == 'import-capture':
        point = store.put(read_json(args.point))
        evidence = store.put(read_json(args.collection_evidence))
        sample = store.put({'version': 'r3-pcap-traffic-sample-v1', 'blob_ref': store.blob(args.pcap.read_bytes()),
            'point_ref': point['ref'], 'window_start': evidence['started_at'], 'window_end': evidence['ended_at'],
            'evidence_refs': [evidence['ref']]})
        emit(None, sample)
    elif args.command == 'request':
        value = store.put({'version': 'r3-identify-request-v1', 'task_id': args.task_id,
            'operation_id': None, 'service_id': None, 'execution_context_ref': None,
            'scope': {'mode': 'samples', 'flow_ids': []}, 'traffic_refs': args.traffic_ref,
            'profile_ref': profile['ref'], 'profile': {k: profile[k] for k in PROFILE | {'lifetime_profile_ref'}}})
        emit(args.output, value)
    elif args.command == 'invoke':
        value = FunctionInstance(store, profile['implementation_ref'], 'identify', IdentifyFunction()).invoke(read_json(args.input))
        emit(args.output, value)
        return 0 if value.get('status') == 'completed' else 1
    elif args.command == 'serve':
        serve(args.state, args.port)
    return 0
