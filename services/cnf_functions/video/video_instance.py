"""Edge worker for controlled media tasks, authenticated output and real ingress."""
import argparse
from contextlib import closing
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import threading
from urllib.parse import urlsplit
from uuid import uuid4

from services.cnf_functions.common.function_host import private_record, worker_identity
from services.cnf_functions.common.function_instance import RecordStore, exact, now
from services.cnf_functions.common.function_json import parse_json, read_json
from services.cnf_functions.common.function_mutations import MutatingFunctionInstance
from services.cnf_functions.common.function_resources import worker_limits
from services.cnf_functions.video.media_tools import MediaTools
from services.cnf_functions.common.traffic_capture import reference
from services.cnf_functions.video.video_function import VideoFunction
from services.cnf_functions.video.video_profile import register


def toolchain(runtime, settings):
    tools = MediaTools(runtime['tools']['ffmpeg']['path'], runtime['tools']['ffprobe']['path'],
        timeout_seconds=settings['tool_timeout_seconds'], max_output_bytes=settings['max_media_bytes'])
    identity = tools.identity()
    for name in identity:
        if identity[name]['binary_sha256'] != runtime['tools'][name]['sha256'] or identity[name]['version'] != runtime['tools'][name]['version']:
            raise ValueError('Actual FFmpeg runtime differs from its immutable preparation')
    return tools, identity


def initialize(state, instance_id, settings, runtime, placement):
    state = Path(state)
    if (state / 'instance.json').exists() or not re.fullmatch('[a-z][a-z0-9-]{0,62}', instance_id):
        raise ValueError('Use a new valid logical video instance')
    exact(settings, {'version', 'data_address', 'data_port', 'control_port', 'location', 'gateway_addresses',
        'worker_limits', 'max_media_bytes', 'tool_timeout_seconds', 'processing'})
    if settings['version'] != 'r3-video-instance-settings-v1':
        raise ValueError('Unknown video instance settings')
    for key in ('data_port', 'control_port'):
        if type(settings[key]) is not int or not 1024 <= settings[key] <= 65535:
            raise ValueError('Use explicit unprivileged service ports')
    store = RecordStore(state)
    _, identity = toolchain(runtime, settings)
    profile = register(store, instance_id, settings, identity)
    descriptor = {'version': 'r3-video-instance-v1', 'instance_id': instance_id,
        'settings': settings, 'runtime': runtime, 'placement': placement, 'profile_ref': profile['ref']}
    with (state / 'instance.json').open('x', encoding='utf-8') as stream:
        json.dump(descriptor, stream, indent=2)
    return descriptor


def serve(state):
    state = Path(state)
    descriptor = read_json(state / 'instance.json')
    settings = descriptor['settings']
    store = RecordStore(state)
    tools, identities = toolchain(descriptor['runtime'], settings)
    profile = register(store, descriptor['instance_id'], settings, identities)
    if profile['ref'] != descriptor['profile_ref']:
        raise ValueError('Video source changed; deploy a new immutable revision')
    placement = descriptor['placement']
    if Path('/etc/machine-id').read_text().strip() != placement['machine_id']:
        raise ValueError('Worker host differs from its observed Kubernetes-node mapping')
    runtime, identity_records = worker_identity(store, profile['implementation_ref'], __file__)
    node_bindings = [placement['node_binding']]
    placement_record = private_record(store, 'r3-video-host-node-mapping-v1',
        {'host_ref': runtime['host_ref'], **placement}, [runtime['host_ref']])
    if settings['worker_limits']['cpu_millicores'] != 1000:
        raise ValueError('This host-worker profile uses one logical CPU, not arbitrary CPU quotas')
    os.sched_setaffinity(0, {max(os.sched_getaffinity(0))})
    guards = worker_limits(store, runtime['worker_ref'], settings['worker_limits'])
    handler = VideoFunction(store, descriptor['instance_id'], profile, tools, settings, runtime, node_bindings)
    function = MutatingFunctionInstance(store, profile['implementation_ref'], 'video_process', handler)
    with closing(store.connect()) as db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS video_ingress(event_id TEXT PRIMARY KEY,record_ref TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS video_access(slot_id TEXT PRIMARY KEY,service_id TEXT NOT NULL,
                credential_hash TEXT NOT NULL,endpoint_ref TEXT NOT NULL,binding_ref TEXT NOT NULL,generation_ref TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS video_delivery_events(event_id TEXT PRIMARY KEY,record_ref TEXT NOT NULL);
        ''')
        db.commit()
    endpoint = {'instance_id': descriptor['instance_id'], 'location': settings['location'], 'protocol': 'HTTP',
        'address': settings['data_address'], 'port': settings['data_port'], 'runtime_bindings': [runtime],
        'state': 'ready', 'observed_at': now(), 'evidence_refs': [runtime['worker_ref'], guards['ref']]}
    endpoint_ref = 'r3:http-target-endpoint:' + reference(endpoint).split(':')[1]
    target = store.bind(endpoint_ref, {'version': 'r3-http-target-endpoint-v1',
        'schema': {'type': 'object', 'properties': {'endpoint': {'const': endpoint},
            'http': {'const': {'path': '/payload', 'generation_ref': runtime['worker_ref']}}},
            'required': ['endpoint', 'http'], 'additionalProperties': False},
        'content': {'endpoint': endpoint, 'http': {'path': '/payload', 'generation_ref': runtime['worker_ref']}},
        'evidence_refs': [runtime['worker_ref'], guards['ref']]})
    records = [store.get(profile['implementation_ref']), *identity_records, guards, target]

    class Replies(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def reply(self, code, value, *, binary=False, event_id=None):
            raw = value if binary else json.dumps(value, allow_nan=False).encode()
            self.send_response(code);self.send_header('Content-Type', 'video/mp4' if binary else 'application/json')
            self.send_header('Content-Length', str(len(raw)));self.send_header('Connection', 'close')
            if event_id:
                self.send_header('X-R3-Delivery-Event', event_id)
            self.end_headers();self.wfile.write(raw)
        def body(self, maximum):
            self.connection.settimeout(20)
            lengths = self.headers.get_all('Content-Length', [])
            if self.headers.get('Transfer-Encoding') or len(lengths) != 1:
                raise ValueError('Unsupported request framing')
            length = int(lengths[0])
            if not 0 < length <= maximum:
                raise ValueError('Request exceeds its bounded input scope')
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError('Incomplete input')
            return raw

    class Data(Replies):
        def do_GET(self):
            if self.path == '/healthz':
                self.reply(200, {'endpoint_ref': endpoint_ref, 'generation_ref': runtime['worker_ref']})
            elif self.path == '/descriptor':
                self.reply(200, {'target': target, 'records': records})
            elif re.fullmatch('/outputs/[a-f0-9]{32}', self.path):
                self.output(self.path.rsplit('/', 1)[1])
            else:
                self.reply(404, {'error': 'Unknown media endpoint'})
        def output(self, slot_id):
            self.connection.settimeout(20)
            credential = self.headers.get('X-R3-Business-Credential', '')
            if not re.fullmatch('[a-f0-9]{64}', credential):
                self.reply(401, {'error': 'Business output credential is required'});return
            with closing(store.connect()) as db:
                access = db.execute('SELECT service_id,credential_hash,endpoint_ref,binding_ref,generation_ref FROM video_access WHERE slot_id=?', (slot_id,)).fetchone()
            if not access or access[1] != hashlib.sha256(credential.encode()).hexdigest() or access[4] != runtime['worker_ref']:
                self.reply(401, {'error': 'Output credential or worker generation differs'});return
            planned = store.get(access[2], 'r3-video-output-endpoint-v1')['content']
            with closing(store.connect()) as db:
                row = db.execute('SELECT media_ref FROM video_outputs WHERE slot_ref=?', (planned['slot_ref'],)).fetchone()
            if not row or row[0] is None:
                self.reply(409, {'error': 'Output is not yet fully verified and published'});return
            media = store.get(row[0], 'r3-video-media-v1')['content']
            if media['service_id'] != access[0] or media['output_slot_ref'] != planned['slot_ref'] or media['partial']:
                self.reply(409, {'error': 'Output ownership or completeness differs'});return
            raw = store.read_blob(media['blob_ref'], settings['max_media_bytes'])
            event_id = uuid4().hex
            event = private_record(store, 'r3-video-output-send-v1', {'event_id': event_id,
                'output_media_ref': row[0], 'endpoint_ref': access[2], 'binding_ref': access[3], 'service_id': access[0],
                'generation_ref': runtime['worker_ref'], 'sha256': media['sha256'], 'bytes': len(raw),
                'peer': list(self.client_address), 'local': list(self.connection.getsockname()),
                'observed_at': now(), 'business_receipt_asserted': False}, [row[0], access[2]])
            with closing(store.connect()) as db:
                db.execute('INSERT INTO video_delivery_events VALUES(?,?)', (event_id, event['ref']));db.commit()
            self.reply(200, raw, binary=True, event_id=event_id)
        def do_POST(self):
            event_id = self.headers.get('X-R3-Transfer-Id', '')
            if self.path != '/payload' or self.client_address[0] not in settings['gateway_addresses'] or not re.fullmatch('[a-f0-9]{32}', event_id):
                self.reply(403, {'error': 'Use the registered ingress source and transfer identity'});return
            try:
                raw = self.body(settings['max_media_bytes'])
                blob_ref = store.blob(raw)
                with closing(store.connect()) as db:
                    old = db.execute('SELECT record_ref FROM video_ingress WHERE event_id=?', (event_id,)).fetchone()
                if old:
                    ingress = store.get(old[0], 'r3-video-ingress-v1')
                    if ingress['content']['worker_ref'] != runtime['worker_ref'] or ingress['content']['blob_ref'] != blob_ref:
                        raise ValueError('Transfer identity is already bound to another input or worker generation')
                else:
                    ingress = private_record(store, 'r3-video-ingress-v1', {'event_id': event_id, 'blob_ref': blob_ref,
                        'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw), 'worker_ref': runtime['worker_ref'],
                        'peer': list(self.client_address), 'local': list(self.connection.getsockname()), 'observed_at': now()})
                    with closing(store.connect()) as db:
                        db.execute('INSERT INTO video_ingress VALUES(?,?)', (event_id, ingress['ref']));db.commit()
                self.reply(200, {'version': 'r3-video-ingress-receipt-v1', 'ingress_ref': ingress['ref'], 'event_id': event_id,
                    'blob_ref': blob_ref, 'received_bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()})
            except (OSError, ValueError) as error:
                self.reply(400, {'error': str(error)})

    data = ThreadingHTTPServer((settings['data_address'], settings['data_port']), Data)
    data.daemon_threads = True
    thread = threading.Thread(target=data.serve_forever, daemon=True);thread.start()
    def health():
        actual_guards = worker_limits(store, runtime['worker_ref'], settings['worker_limits'])
        return {'instance': {'instance_id': descriptor['instance_id'], 'function_id': 'edge-video-processing',
            'implementation_ref': profile['implementation_ref'], 'configuration_ref': profile['configuration_ref'],
            'runtime_bindings': [runtime], 'node_bindings': node_bindings,
            'state': 'ready' if thread.is_alive() else 'not_ready', 'observed_at': now(),
            'evidence_refs': [actual_guards['ref'], placement_record['ref']]},
            'profile': profile, 'target': target, 'generation_ref': runtime['worker_ref'],
            'worker_limits': actual_guards, 'data_address': settings['data_address'], 'data_port': settings['data_port']}

    class Control(Replies):
        def do_GET(self):
            path = urlsplit(self.path).path
            if path == '/healthz':
                self.reply(200, health())
            elif path.startswith('/records/'):
                try:
                    self.reply(200, store.get(path.removeprefix('/records/')))
                except ValueError:
                    self.reply(404, {'error': 'Unknown immutable record'})
            elif path.startswith('/events/'):
                event_id = path.rsplit('/', 1)[1]
                with closing(store.connect()) as db:
                    row = db.execute('SELECT record_ref FROM video_delivery_events WHERE event_id=?', (event_id,)).fetchone()
                self.reply(200, store.get(row[0])) if row else self.reply(404, {'error': 'Unknown output event'})
            else:
                self.reply(404, {'error': 'Unknown management endpoint'})
        def do_POST(self):
            if self.path != '/invoke' or self.headers.get('Origin') or self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                self.reply(403, {'error': 'Use the loopback JSON operator channel'});return
            try:
                value = function.invoke(parse_json(self.body(128 * 1024)))
                self.reply(202 if value['version'] == 'r3-function-task-status-v1' else 200, value)
            except (OSError, ValueError) as error:
                self.reply(400, {'error': str(error)})

    control = ThreadingHTTPServer(('127.0.0.1', settings['control_port']), Control)
    control.daemon_threads = True
    with (state / 'runtime.json').open('w', encoding='utf-8') as stream:
        json.dump(health(), stream, indent=2)
    try:
        control.serve_forever()
    finally:
        control.server_close();data.shutdown();data.server_close();thread.join(timeout=3)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    sub = parser.add_subparsers(dest='command', required=True)
    init = sub.add_parser('init')
    init.add_argument('--instance-id', required=True)
    init.add_argument('--settings', type=Path, required=True)
    init.add_argument('--runtime', type=Path, required=True)
    init.add_argument('--placement', type=Path, required=True)
    sub.add_parser('serve')
    args = parser.parse_args(argv)
    if args.command == 'init':
        print(json.dumps(initialize(args.state, args.instance_id, read_json(args.settings), read_json(args.runtime), read_json(args.placement))))
    else:
        serve(args.state)


if __name__ == '__main__':
    main()
