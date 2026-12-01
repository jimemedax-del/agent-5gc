"""Real HTTP forwarding must obey business, content and configuration gates."""
from contextlib import closing
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import secrets
import socket
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
import zipfile

from services.cnf_functions.common.function_instance import RecordStore
from services.cnf_functions.steer.http_steering import SteeringConflict, SteeringEngine, data_server


def body():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as z:
        z.writestr('payload.txt', b'actual-file-content')
    return stream.getvalue()


class SteeringTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = RecordStore(self.temp.name)
        generation = self.store.put({'version': 'test-generation', 'name': 'ingress-current'})
        self.received = [[], []]
        self.targets = []
        for index in range(2):
            target_generation = self.store.put({'version': 'test-generation', 'name': 'target-' + str(index)})
            target = self.store.put({'version': 'test-endpoint', 'index': index})
            received = self.received[index]
            generation_ref, endpoint_ref = target_generation['ref'], target['ref']
            def handler_factory(received, generation_ref, endpoint_ref):
                class Handler(BaseHTTPRequestHandler):
                    def log_message(self, *args):
                        pass
                    def do_GET(self):
                        data = json.dumps({'generation_ref': generation_ref, 'endpoint_ref': endpoint_ref}).encode()
                        self.send_response(200);self.send_header('Content-Length', str(len(data)))
                        self.end_headers();self.wfile.write(data)
                    def do_POST(self):
                        data = self.rfile.read(int(self.headers['Content-Length']))
                        received.append({'bytes': data, 'event_id': self.headers['X-R3-Transfer-Id']})
                        self.send_response(200);self.send_header('Content-Type', 'application/octet-stream')
                        self.send_header('Content-Length', str(len(data)))
                        self.end_headers();self.wfile.write(data)
                return Handler
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler_factory(received, generation_ref, endpoint_ref))
            self.start(server)
            self.targets.append({'endpoint_ref': endpoint_ref, 'address': '127.0.0.1', 'port': server.server_port,
                                 'path': '/payload', 'generation_ref': generation_ref})
        self.engine = SteeringEngine(self.store, generation['ref'], ['127.0.0.1/32'], [t['port'] for t in self.targets])
        owner = self.store.put({'version': 'test-operator-proof', 'scope': 'independent-capability-fixture'})
        self.owner = owner['ref']
        self.binding = self.store.put({'version': 'r3-http-business-binding-v1', 'service_id': 'business-a',
            'state': 'active', 'owner_evidence_ref': owner['ref']})['ref']
        self.credential = secrets.token_hex(32)
        self.engine.register_binding('business-a', self.binding, self.credential)
        self.server = data_server(self.engine, '127.0.0.1', 0)
        self.start(self.server)

    def start(self, server):
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def cleanup():
            server.shutdown();server.server_close();thread.join(timeout=3)
        self.addCleanup(cleanup)

    def send(self, payload, credential=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            connection.request('POST', '/data', payload, headers={'Content-Type': 'video/mp4',
                'X-R3-Business-Credential': self.credential if credential is None else credential})
            response = connection.getresponse()
            return response.status, response.read(), response.getheader('X-R3-Forwarding-Event')
        finally:
            connection.close()

    def install(self, index=0, **kwargs):
        return self.engine.install(self.binding, self.targets[index], ['file_transfer'],
                                   owner_ref=self.owner, **kwargs)

    def test_actual_bytes_reach_only_selected_target_and_change_for_new_requests(self):
        first = self.install(base_state='absent', expected_ref=None)
        data = body()
        status, received, event = self.send(data)
        self.assertEqual((status, received), (200, data))
        self.assertEqual(len(self.received[0]), 1)
        self.assertEqual(len(self.received[1]), 0)
        self.assertEqual(self.received[0][0]['event_id'], event)
        second = self.install(1, base_state='present', expected_ref=first['ref'])
        self.assertEqual(self.send(data)[:2], (200, data))
        self.assertEqual([len(v) for v in self.received], [1, 1])
        self.engine.remove(self.binding, second['ref'])
        self.assertEqual(self.send(data)[0], 409)
        self.assertEqual([len(v) for v in self.received], [1, 1])

    def test_wrong_content_is_not_forwarded_despite_claimed_video_mime(self):
        self.install(base_state='absent', expected_ref=None)
        self.assertEqual(self.send(b'unknown encrypted-or-opaque content')[0], 422)
        self.assertEqual([len(v) for v in self.received], [0, 0])

    def test_request_already_authenticated_keeps_its_target_during_update(self):
        first = self.install(base_state='absent', expected_ref=None)
        authenticated = threading.Event()
        original = self.engine.authenticate
        def observe(credential):
            result = original(credential)
            authenticated.set()
            return result
        payload = body()
        with patch.object(self.engine, 'authenticate', side_effect=observe):
            with socket.create_connection(('127.0.0.1', self.server.server_port), timeout=5) as client:
                headers = ('POST /data HTTP/1.1\r\nHost: test\r\nContent-Length: ' + str(len(payload))
                    + '\r\nX-R3-Business-Credential: ' + self.credential + '\r\n\r\n').encode()
                client.sendall(headers)
                self.assertTrue(authenticated.wait(3), 'Request did not acquire its route snapshot')
                self.install(1, base_state='present', expected_ref=first['ref'])
                client.sendall(payload)
                with http.client.HTTPResponse(client) as response:
                    response.begin()
                    self.assertEqual((response.status, response.read()), (200, payload))
        self.assertEqual([len(v) for v in self.received], [1, 0])
        self.assertEqual(self.send(payload)[:2], (200, payload))
        self.assertEqual([len(v) for v in self.received], [1, 1])

    def test_wrong_business_credential_cannot_use_another_route(self):
        self.install(base_state='absent', expected_ref=None)
        self.assertEqual(self.send(body(), secrets.token_hex(32))[0], 401)
        self.assertEqual([len(v) for v in self.received], [0, 0])

    def test_changed_route_and_foreign_endpoint_generation_are_not_overwritten(self):
        first = self.install(base_state='absent', expected_ref=None)
        with self.assertRaises(SteeringConflict):
            self.install(1, base_state='absent', expected_ref=None)
        self.assertEqual(self.engine.current(self.binding)['ref'], first['ref'])
        stale = {**self.targets[1], 'generation_ref': self.targets[0]['generation_ref']}
        with self.assertRaisesRegex(ValueError, 'generation'):
            self.engine.install(self.binding, stale, ['file_transfer'], base_state='present',
                                expected_ref=first['ref'], owner_ref=self.owner)
        self.assertEqual(self.engine.current(self.binding)['ref'], first['ref'])

    def test_forwarding_event_binds_actual_payload_and_selected_route(self):
        route = self.install(base_state='absent', expected_ref=None)
        data = body()
        _, _, event_id = self.send(data)
        with closing(self.store.connect()) as db:
            ref = db.execute('SELECT event_ref FROM steering_events WHERE event_id=?', (event_id,)).fetchone()[0]
        event = self.store.get(ref)
        self.assertEqual(event['request_sha256'], hashlib.sha256(data).hexdigest())
        self.assertEqual(event['response_sha256'], event['request_sha256'])
        self.assertEqual(event['route_ref'], route['ref'])
        self.assertEqual(event['classification']['category'], 'file_transfer')
        self.assertEqual(event['downstream_peer'][1], self.targets[0]['port'])


if __name__ == '__main__':
    unittest.main()
