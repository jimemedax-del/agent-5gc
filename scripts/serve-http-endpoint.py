#!/usr/bin/env python3
"""Controlled HTTP echo endpoint for independent steering verification only."""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.cnf_functions.common.function_host import private_record, worker_identity
from services.cnf_functions.common.function_instance import RecordStore, now
from services.cnf_functions.common.traffic_capture import reference


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--address', required=True)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--location', required=True)
    args = parser.parse_args()
    ipaddress.ip_address(args.address)
    store = RecordStore(args.state)
    implementation = private_record(store, 'r3-http-fixture-implementation-v1', {
        'purpose': 'independent_steering_verification', 'source_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})
    runtime, identities = worker_identity(store, implementation['ref'], __file__)
    generation = runtime['worker_ref']
    endpoint = {'instance_id': None, 'location': args.location, 'protocol': 'HTTP',
        'address': args.address, 'port': args.port, 'runtime_bindings': [runtime], 'state': 'ready',
        'observed_at': now(), 'evidence_refs': [generation]}
    name = 'r3:http-target-endpoint:' + reference(endpoint).split(':')[1]
    target = store.bind(name, {'version': 'r3-http-target-endpoint-v1',
        'schema': {'type': 'object', 'properties': {'endpoint': {'const': endpoint},
                    'http': {'const': {'path': '/payload', 'generation_ref': generation}}},
                   'required': ['endpoint', 'http'], 'additionalProperties': False},
        'content': {'endpoint': endpoint, 'http': {'path': '/payload', 'generation_ref': generation}},
        'evidence_refs': [generation]})
    records = [implementation, *identities, target]
    events = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def reply(self, code, body, content_type='application/json'):
            self.send_response(code);self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)));self.end_headers();self.wfile.write(body)
        def do_GET(self):
            if self.path == '/healthz':
                self.reply(200, json.dumps({'endpoint_ref': name, 'generation_ref': generation}).encode())
            elif self.path == '/descriptor':
                self.reply(200, json.dumps({'target': target, 'records': records}).encode())
            elif self.path.startswith('/events/') and self.path.split('/')[-1] in events:
                self.reply(200, json.dumps(store.get(events[self.path.split('/')[-1]])).encode())
            else:
                self.reply(404, b'{}')
        def do_POST(self):
            self.connection.settimeout(15)
            event = self.headers.get('X-R3-Transfer-Id', '')
            length = int(self.headers.get('Content-Length', '0'))
            if self.path != '/payload' or not re.fullmatch('[a-f0-9]{32}', event) or not 0 < length <= 16 * 1024 * 1024:
                self.reply(400, b'{}');return
            payload = self.rfile.read(length)
            if len(payload) != length:
                self.reply(400, b'{}');return
            received = private_record(store, 'r3-http-endpoint-receive-v1', {'event_id': event,
                'endpoint_ref': name, 'generation_ref': generation, 'request_sha256': hashlib.sha256(payload).hexdigest(),
                'request_bytes': len(payload), 'peer': list(self.client_address),
                'local': list(self.connection.getsockname()), 'observed_at': now()})
            events[event] = received['ref']
            self.reply(200, payload, 'application/octet-stream')

    server = ThreadingHTTPServer((args.address, args.port), Handler)
    server.daemon_threads = True
    with (args.state / 'endpoint.json').open('w', encoding='utf-8') as stream:
        json.dump({'target': target, 'records': records}, stream, indent=2)
    server.serve_forever()


if __name__ == '__main__':
    main()
