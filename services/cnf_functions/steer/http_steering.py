"""Classification-gated HTTP steering data plane, configured by trusted adapters.

This module makes no placement decisions. Each authenticated business has an
explicit target and content rule. Configuration changes apply to requests whose
route snapshot is acquired after the change; existing requests retain theirs.
"""
from contextlib import closing
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import re
from uuid import uuid4

from services.cnf_functions.common.function_instance import exact, now, strings
from services.cnf_functions.common.http_traffic_candidate import MAX_SAMPLE_BYTES, classify_http_payload


class SteeringConflict(ValueError):
    pass


class SteeringEngine:
    def __init__(self, store, generation_ref, allowed_networks, allowed_ports, *, max_body_bytes=16 * 1024 * 1024):
        self.store, self.generation_ref = store, generation_ref
        store.get(generation_ref)
        self.networks = [ipaddress.ip_network(value) for value in allowed_networks]
        if not self.networks or not allowed_ports or any(type(p) is not int or not 1 <= p <= 65535 for p in allowed_ports):
            raise ValueError('Steering requires an explicit target network/port scope')
        self.ports = set(allowed_ports)
        if type(max_body_bytes) is not int or not 1 <= max_body_bytes <= 64 * 1024 * 1024:
            raise ValueError('Invalid bounded HTTP body size')
        self.max_body_bytes = max_body_bytes
        with closing(store.connect()) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS steering_bindings(
                    binding_ref TEXT PRIMARY KEY, service_id TEXT NOT NULL,
                    credential_hash TEXT UNIQUE NOT NULL, record_ref TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS steering_routes(
                    binding_ref TEXT PRIMARY KEY, route_ref TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS steering_events(
                    event_id TEXT PRIMARY KEY, event_ref TEXT NOT NULL);
            ''')
            db.commit()

    def register_binding(self, service_id, binding_ref, credential):
        if not isinstance(service_id, str) or not service_id or not re.fullmatch('[a-f0-9]{64}', credential):
            raise ValueError('Invalid registered business credential')
        binding = self.store.get(binding_ref, 'r3-http-business-binding-v1')
        if binding['service_id'] != service_id or binding['state'] != 'active':
            raise ValueError('Business binding is not current/active')
        self.store.get(binding['owner_evidence_ref'])
        credential_hash = hashlib.sha256(credential.encode()).hexdigest()
        record = self.store.put({'version': 'r3-http-ingress-binding-v1', 'service_id': service_id,
            'binding_ref': binding_ref, 'credential_sha256': credential_hash})
        with closing(self.store.connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT record_ref FROM steering_bindings WHERE binding_ref=?', (binding_ref,)).fetchone()
            if old and old[0] != record['ref']:
                raise SteeringConflict('Binding already has another business credential')
            db.execute('INSERT OR IGNORE INTO steering_bindings VALUES(?,?,?,?)',
                       (binding_ref, service_id, credential_hash, record['ref']))
            db.commit()
        return record

    def target(self, endpoint):
        exact(endpoint, {'endpoint_ref', 'address', 'port', 'path', 'generation_ref'})
        address = ipaddress.ip_address(endpoint['address'])
        if not any(address in network for network in self.networks) or type(endpoint['port']) is not int or endpoint['port'] not in self.ports:
            raise ValueError('Target lies outside the controlled network/port scope')
        if endpoint['path'] != '/payload':
            raise ValueError('Unregistered target application path')
        self.store.get(endpoint['endpoint_ref'])
        self.store.get(endpoint['generation_ref'])
        connection = http.client.HTTPConnection(str(address), endpoint['port'], timeout=5)
        try:
            connection.request('GET', '/healthz')
            response = connection.getresponse()
            raw = response.read(65537)
            if response.status != 200 or len(raw) > 65536:
                raise ValueError('Target readiness query failed')
            value = json.loads(raw)
            if value.get('generation_ref') != endpoint['generation_ref'] or value.get('endpoint_ref') != endpoint['endpoint_ref']:
                raise ValueError('Target process generation differs from the registered endpoint')
            return self.store.put({'version': 'r3-http-target-readiness-v1', 'endpoint': endpoint,
                'response': value, 'observed_at': now()})['ref']
        finally:
            connection.close()

    def current(self, binding_ref):
        with closing(self.store.connect()) as db:
            row = db.execute('SELECT route_ref FROM steering_routes WHERE binding_ref=?', (binding_ref,)).fetchone()
        return self.store.get(row[0]) if row else None

    def install(self, binding_ref, endpoint, detected_types, *, base_state, expected_ref, owner_ref, before_write=None):
        strings(detected_types, nonempty=True)
        if not set(detected_types) <= {'video', 'file_transfer'}:
            raise ValueError('Only registered content types may pass the steering gate')
        if base_state not in ('present', 'absent') or (base_state == 'present') != (expected_ref is not None):
            raise ValueError('Routing requires an explicit known baseline')
        owner = self.store.get(owner_ref)
        readiness = self.target(endpoint)
        with closing(self.store.connect()) as db:
            binding = db.execute('SELECT service_id FROM steering_bindings WHERE binding_ref=?', (binding_ref,)).fetchone()
        if not binding:
            raise ValueError('Business has no authenticated ingress binding')
        route = self.store.put({'version': 'r3-http-business-route-v1', 'service_id': binding[0],
            'binding_ref': binding_ref, 'generation_ref': self.generation_ref, 'endpoint': endpoint,
            'detected_types': detected_types, 'owner_ref': owner['ref'], 'readiness_ref': readiness,
            'effective_for': 'subsequently_accepted_http_requests', 'recorded_at': now()})
        with closing(self.store.connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            current_binding = db.execute('SELECT service_id FROM steering_bindings WHERE binding_ref=?', (binding_ref,)).fetchone()
            if current_binding != binding:
                raise SteeringConflict('Business binding changed during readiness checks')
            row = db.execute('SELECT route_ref FROM steering_routes WHERE binding_ref=?', (binding_ref,)).fetchone()
            if (row[0] if row else None) != expected_ref:
                raise SteeringConflict('Routing baseline changed; no configuration was overwritten')
            if before_write is not None:
                before_write()
            db.execute('INSERT INTO steering_routes VALUES(?,?) ON CONFLICT(binding_ref) DO UPDATE SET route_ref=excluded.route_ref',
                       (binding_ref, route['ref']))
            db.commit()
        return route

    def remove(self, binding_ref, expected_ref):
        with closing(self.store.connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT route_ref FROM steering_routes WHERE binding_ref=?', (binding_ref,)).fetchone()
            if row is None or row[0] != expected_ref:
                raise SteeringConflict('Refuse to remove a missing or changed route')
            db.execute('DELETE FROM steering_routes WHERE binding_ref=?', (binding_ref,))
            db.commit()
        return self.store.put({'version': 'r3-http-route-withdrawal-v1', 'binding_ref': binding_ref,
            'removed_route_ref': expected_ref, 'observed_at': now(), 'state': 'absent'})

    def authenticate(self, credential):
        if not re.fullmatch('[a-f0-9]{64}', credential):
            raise PermissionError('Missing or invalid business credential')
        digest = hashlib.sha256(credential.encode()).hexdigest()
        with closing(self.store.connect()) as db:
            row = db.execute('SELECT binding_ref,service_id FROM steering_bindings WHERE credential_hash=?', (digest,)).fetchone()
        if not row:
            raise PermissionError('Unknown business credential')
        route = self.current(row[0])
        if route is None or route['generation_ref'] != self.generation_ref:
            raise SteeringConflict('Business route is absent or awaits generation revalidation')
        return row[0], row[1], route

    def event(self, value):
        record = self.store.put(value)
        with closing(self.store.connect()) as db:
            db.execute('INSERT INTO steering_events VALUES(?,?)', (record['event_id'], record['ref']))
            db.commit()
        return record


def data_server(engine, address, port):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.0'

        def log_message(self, *args):
            pass

        def reply(self, status, body, content_type='application/json', event_id=None):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            if event_id:
                self.send_header('X-R3-Forwarding-Event', event_id)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.connection.settimeout(15)
            event_id = uuid4().hex
            event = {'version': 'r3-http-forwarding-event-v1', 'event_id': event_id,
                'generation_ref': engine.generation_ref, 'accepted_at': now(),
                'ingress_peer': list(self.client_address), 'ingress_local': list(self.connection.getsockname()),
                'binding_ref': None, 'service_id': None, 'route_ref': None, 'classification': None,
                'request_sha256': None, 'request_bytes': None, 'response_sha256': None,
                'response_bytes': None, 'downstream_peer': None, 'downstream_local': None,
                'downstream_attempted': False, 'downstream_response_received': False,
                'outcome': 'not_forwarded', 'error': None}
            code, content_type, body = 400, 'application/json', b''
            connection = None
            try:
                if self.path != '/data' or self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
                    raise ValueError('Unsupported data request path or framing')
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= engine.max_body_bytes:
                    raise ValueError('HTTP body lies outside the registered bounded scope')
                binding, service, route = engine.authenticate(self.headers.get('X-R3-Business-Credential', ''))
                event.update(binding_ref=binding, service_id=service, route_ref=route['ref'])
                payload = self.rfile.read(length)
                if len(payload) != length:
                    raise ValueError('Incomplete business payload')
                classification = classify_http_payload(payload[:MAX_SAMPLE_BYTES], len(payload))
                event.update(classification=classification, request_sha256=hashlib.sha256(payload).hexdigest(), request_bytes=len(payload))
                if classification['category'] not in route['detected_types']:
                    code = 422
                    raise ValueError('Observed content does not satisfy this business routing rule')
                endpoint = route['endpoint']
                engine.target(endpoint)
                connection = http.client.HTTPConnection(endpoint['address'], endpoint['port'], timeout=15)
                connection.connect()
                event.update(downstream_attempted=True, downstream_peer=list(connection.sock.getpeername()),
                             downstream_local=list(connection.sock.getsockname()))
                connection.request('POST', endpoint['path'], payload, headers={
                    'Content-Type': 'application/octet-stream', 'X-R3-Transfer-Id': event_id})
                response = connection.getresponse()
                received = response.read(engine.max_body_bytes + 1)
                if len(received) > engine.max_body_bytes:
                    raise ValueError('Downstream response exceeds the declared transfer scope')
                event.update(downstream_response_received=True, response_bytes=len(received),
                    response_sha256=hashlib.sha256(received).hexdigest(), backend_status=response.status, outcome='response_received')
                code, content_type, body = response.status, response.getheader('Content-Type', 'application/octet-stream'), received
            except (PermissionError, SteeringConflict, ValueError, OSError, http.client.HTTPException) as error:
                if isinstance(error, PermissionError):
                    code = 401
                elif isinstance(error, SteeringConflict):
                    code = 409
                elif event['downstream_attempted']:
                    code = 502
                    event['outcome'] = 'unknown'
                event['error'] = {'code': type(error).__name__, 'message': str(error)}
                body = json.dumps({'error': event['error'], 'event_id': event_id}).encode()
            finally:
                if connection is not None:
                    connection.close()
                event['recorded_at'] = now()
                engine.event(event)
            self.reply(code, body, content_type, event_id)

    server = ThreadingHTTPServer((address, port), Handler)
    server.daemon_threads = True
    return server
