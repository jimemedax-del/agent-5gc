"""Capture lifetimes, reassembly, content evidence and durable task identity."""
import copy
from datetime import datetime, timedelta, timezone
import io
import hashlib
from pathlib import Path
import struct
import threading
from tempfile import TemporaryDirectory
import unittest
import zipfile

from services.cnf_functions.common.function_instance import FunctionInstance, RecordStore, PROFILE
from services.cnf_functions.identify.identify_function import IdentifyFunction
from services.cnf_functions.identify.identify_profile import register
from services.cnf_functions.common.traffic_capture import decode_capture, http_bodies, reassemble


def packet(seq, payload=b'', flags=16, reverse=False):
    src, dst = (b'\x0a\x00\x00\x02', b'\x0a\x00\x00\x01') if reverse else (b'\x0a\x00\x00\x01', b'\x0a\x00\x00\x02')
    sport, dport = (8080, 41000) if reverse else (41000, 8080)
    tcp = struct.pack('>HHIIBBHHH', sport, dport, seq, 0, 5 << 4, flags, 4096, 0, 0) + payload
    return struct.pack('>BBHHHBBH4s4s', 0x45, 0, 20 + len(tcp), 1, 0, 64, 6, 0, src, dst) + tcp


def pcap(frames):
    data = struct.pack('<IHHIIII', 0xa1b2c3d4, 2, 4, 0, 0, 65535, 101)
    for i, frame in enumerate(frames):
        data += struct.pack('<IIII', 1_700_000_000, i * 1000, len(frame), len(frame)) + frame
    return data


def archive_body():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        archive.writestr('content.bin', b'actual-payload')
    return stream.getvalue()


def flow_capture(body, *, headers=b'Content-Type: video/mp4\r\n'):
    message = b'HTTP/1.1 200 OK\r\n' + headers + b'Content-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body
    return pcap([packet(100, flags=2), packet(900, flags=18, reverse=True),
                 packet(901, message[:30], reverse=True), packet(931, message[30:], reverse=True)])


class IdentificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = RecordStore(Path(self.temp.name))
        self.profile = register(self.store)
        self.instance = FunctionInstance(self.store, self.profile['implementation_ref'], 'identify', IdentifyFunction())

    def request(self, data, *, task='task-1', mode='samples', flow_ids=None):
        evidence = self.store.put({'version': 'test-capture-evidence', 'actual_bytes': len(data)})
        point = self.store.put({'version': 'r3-capture-point-v1', 'cluster_ref': None,
            'node_binding': None, 'path_stage': 'test-fixture', 'runtime_bindings': []})
        sample = self.store.put({'version': 'r3-pcap-traffic-sample-v1', 'blob_ref': self.store.blob(data),
            'point_ref': point['ref'], 'window_start': '2023-11-14T22:13:20+00:00',
            'window_end': '2023-11-14T22:13:21+00:00', 'evidence_refs': [evidence['ref']]})
        return self.store.put({'version': 'r3-identify-request-v1', 'task_id': task,
            'operation_id': None, 'service_id': None, 'execution_context_ref': None,
            'scope': {'mode': mode, 'flow_ids': flow_ids or []}, 'traffic_refs': [sample['ref']],
            'profile_ref': self.profile['ref'], 'profile': {key: self.profile[key] for key in PROFILE | {'lifetime_profile_ref'}}})

    def test_real_packet_bytes_determine_type_not_mime(self):
        receipt = self.instance.invoke(self.request(flow_capture(archive_body())))
        self.assertEqual(receipt['status'], 'completed')
        flows = receipt['result']['flow_records']
        self.assertEqual(len(flows), 1)
        flow = next(iter(flows.values()))
        self.assertEqual(flow['classifications'][0]['detected_type'], 'file_transfer')
        self.assertIsNone(flow['service_ids'])
        self.assertIsNone(flow['session_refs'])
        self.assertEqual(flow['transport_tuple']['src_port'], 41000)

    def test_unknown_payload_is_successfully_analyzed_but_not_labeled(self):
        receipt = self.instance.invoke(self.request(flow_capture(b'not video')))
        self.assertEqual(receipt['status'], 'completed')
        self.assertEqual(next(iter(receipt['result']['flow_records'].values()))['classifications'][0]['detected_type'], 'unknown')

    def test_task_replay_returns_original_receipt_after_reopening_store(self):
        request = self.request(flow_capture(archive_body()))
        before = self.instance.invoke(request)
        reopened = FunctionInstance(RecordStore(self.temp.name), self.profile['implementation_ref'], 'identify', IdentifyFunction())
        self.assertEqual(reopened.invoke(request), before)
        changed = self.store.put({**{k: v for k, v in request.items() if k != 'ref'}, 'scope': {'mode': 'known_flows', 'flow_ids': ['missing']}})
        with self.assertRaisesRegex(ValueError, 'another request'):
            reopened.invoke(changed)

    def test_missing_requested_flow_is_explicit(self):
        receipt = self.instance.invoke(self.request(flow_capture(archive_body()), mode='known_flows', flow_ids=['missing']))
        self.assertEqual(receipt['result']['flow_records'], {})
        self.assertEqual(receipt['result']['unresolved_flows'][0]['flow_id'], 'missing')

    def test_midstream_packets_do_not_invent_connection_identity(self):
        receipt = self.instance.invoke(self.request(pcap([packet(200, b'HTTP/1.1 data')])) )
        self.assertEqual(receipt['status'], 'completed')
        self.assertEqual(receipt['result']['flow_records'], {})
        self.assertTrue(receipt['result']['unresolved_samples'])

    def test_invalid_capture_is_failed_not_unknown_classification(self):
        receipt = self.instance.invoke(self.request(b'not a pcap file with a header'))
        self.assertEqual(receipt['status'], 'failed')
        self.assertIsNone(receipt['result'])
        self.assertTrue(receipt['evidence_refs'])

    def test_future_capture_and_changed_profile_fail(self):
        request = self.request(flow_capture(archive_body()))
        sample = copy.deepcopy(self.store.get(request['traffic_refs'][0]));sample.pop('ref')
        sample['window_end'] = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        sample = self.store.put(sample)
        changed = {k: v for k, v in request.items() if k != 'ref'}
        changed['traffic_refs'] = [sample['ref']]
        self.assertEqual(self.instance.invoke(self.store.put(changed))['status'], 'failed')

    def test_tcp_generation_reuse_gets_distinct_flow_id(self):
        data = pcap([packet(100, flags=2), packet(101, flags=1), packet(100, flags=2)])
        flows = decode_capture(data, 'point')['connections']
        self.assertEqual(len(flows), 2)
        self.assertNotEqual(flows[0]['flow_id'], flows[1]['flow_id'])

    def test_reassembly_handles_out_of_order_retransmission_and_rejects_conflict(self):
        self.assertEqual(reassemble([(3, b'def'), (0, b'abc'), (0, b'abc')]), (b'abcdef', False))
        self.assertEqual(reassemble([(0, b'abc'), (4, b'ef')]), (b'abc', True))
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            reassemble([(0, b'abc'), (1, b'XX')])

    def test_chunked_and_ambiguous_http_framing(self):
        stream = b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n'
        self.assertEqual(http_bodies(stream), [(b'abc', 'chunked')])
        with self.assertRaises(ValueError):
            http_bodies(stream.replace(b'Transfer-Encoding:', b'Content-Length: 10\r\nTransfer-Encoding:'))

    def associated_request(self, *, wrong_tuple=False, wrong_hash=False):
        body = archive_body()
        request = self.request(flow_capture(body))
        sample = self.store.get(request['traffic_refs'][0])
        decoded = decode_capture(self.store.read_blob(sample['blob_ref'], 64 * 1024 * 1024), sample['point_ref'])
        flow = decoded['connections'][0]
        protocol, src, dst, sport, dport = flow['tuple']
        transport = {'protocol': protocol, 'src_ip': src, 'dst_ip': dst, 'src_port': sport, 'dst_port': dport}
        runtime = {'type': 'kubernetes', 'api_version': 'v1', 'kind': 'Pod',
                   'name': 'ue-current', 'uid': 'ue-generation', 'namespace': 'free5gc'}
        plan = self.store.put({'version': 'r3-identify-business-test-plan-v1', 'created_at': '2023-11-14T22:13:19+00:00',
            'cases': {'case': {'service_id': 'video-business', 'runtime_binding': runtime, 'expected_type': 'video'}}})
        client = self.store.put({'version': 'r3-ue-http-transfer-v1', 'service_id': 'video-business',
            'test_case_id': 'case', 'plan_ref': plan['ref'],
            'transport_tuple': {**transport, 'src_port': 99} if wrong_tuple else transport,
            'received_bytes': len(body), 'received_sha256': '0' * 64 if wrong_hash else hashlib.sha256(body).hexdigest(),
            'started_at': '2023-11-14T22:13:20+00:00', 'ended_at': '2023-11-14T22:13:21+00:00',
            'runtime_binding': runtime})
        proof = self.store.put({'version': 'r3-flow-association-v1', 'flow_id': flow['flow_id'],
            'point_ref': sample['point_ref'], 'capture_blob_ref': sample['blob_ref'],
            'service_id': 'video-business', 'session_refs': None, 'client_ref': client['ref'], 'plan_ref': plan['ref']})
        sampled = self.store.put({**{k: v for k, v in sample.items() if k != 'ref'},
                                 'evidence_refs': sample['evidence_refs'] + [proof['ref']]})
        return self.store.put({**{k: v for k, v in request.items() if k != 'ref'},
            'traffic_refs': [sampled['ref']], 'service_id': 'video-business'})

    def test_business_owner_requires_matching_execution_bytes_and_tuple(self):
        result = self.instance.invoke(self.associated_request())
        flow = next(iter(result['result']['flow_records'].values()))
        self.assertEqual(flow['service_ids'], ['video-business'])
        # The requested business type never changes actual ZIP identification.
        self.assertEqual(flow['classifications'][0]['detected_type'], 'file_transfer')
        self.assertIsNone(flow['session_refs'])

    def test_wrong_client_tuple_cannot_claim_a_business_flow(self):
        result = self.instance.invoke(self.associated_request(wrong_tuple=True))
        flow = next(iter(result['result']['flow_records'].values()))
        self.assertIsNone(flow['service_ids'])
        self.assertTrue(result['result']['unresolved_samples'])

    def test_wrong_received_bytes_cannot_claim_a_business_flow(self):
        result = self.instance.invoke(self.associated_request(wrong_hash=True))
        flow = next(iter(result['result']['flow_records'].values()))
        self.assertIsNone(flow['service_ids'])
        self.assertTrue(result['result']['unresolved_samples'])

    def test_running_duplicate_is_not_a_terminal_or_replayed_invocation(self):
        request = self.request(flow_capture(archive_body()))
        entered, finish = threading.Event(), threading.Event()
        actual = self.instance.handler
        class WaitingHandler:
            validate = staticmethod(IdentifyFunction.validate)
            def execute(self, *args):
                entered.set()
                if not finish.wait(5):
                    raise RuntimeError('Test task deadline exceeded')
                return actual.execute(*args)
        self.instance.handler = WaitingHandler()
        values = []
        thread = threading.Thread(target=lambda: values.append(self.instance.invoke(request)))
        thread.start()
        try:
            self.assertTrue(entered.wait(3))
            pending = self.instance.invoke(request)
            self.assertEqual(pending['version'], 'r3-function-task-status-v1')
            self.assertEqual(pending['status'], 'running')
        finally:
            finish.set()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(values[0]['status'], 'completed')
        self.assertEqual(self.instance.invoke(request), values[0])

    def test_immutable_profile_name_cannot_be_rebound(self):
        name = self.profile['ref']
        with self.assertRaisesRegex(ValueError, 'different content'):
            self.store.bind(name, {'version': 'wrong-profile'})
        self.assertEqual(self.store.get(name), self.profile)

    def test_corrupt_capture_blob_is_failed_without_relabeling(self):
        request = self.request(flow_capture(archive_body()))
        sample = self.store.get(request['traffic_refs'][0])
        blob = self.store.get(sample['blob_ref'])
        (self.store.root / 'blobs' / blob['sha256']).write_bytes(b'changed')
        receipt = self.instance.invoke(request)
        self.assertEqual(receipt['status'], 'failed')
        self.assertIsNone(receipt['result'])


if __name__ == '__main__':
    unittest.main()
