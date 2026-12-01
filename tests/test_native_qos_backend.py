"""Actual legacy PFCP fixture plus malformed/negative protocol cases.

The 9168-byte capture is copied without modification from the accepted 2026-11-20
native promotion's qualification/pfcp.pcap. It proves parser regression only;
it does not qualify the new serializer or assurance function.
"""
import hashlib
from pathlib import Path
import struct
import unittest

from services.cnf_functions.assure.native_pfcp import decode
from services.cnf_functions.assure.native_qos_backend import NativeBackend, native_classes


def packet(kind, sequence, cause=None, reverse=False):
    ies = struct.pack('!HHB', 19, 1, cause) if cause is not None else b''
    body = struct.pack('!BBHQ', 0x21, kind, 12 + len(ies), 77 if kind == 53 else 10) + sequence.to_bytes(3, 'big') + b'\0' + ies
    udp = struct.pack('!HHHH', 8805, 8805, len(body) + 8, 0) + body
    addresses = (b'\xc0\x00\x02\x01', b'\xc0\x00\x02\x02')
    if reverse:
        addresses = addresses[::-1]
    ip = struct.pack('!BBHHHBBH4s4s', 0x45, 0, len(udp) + 20, 1, 0, 64, 17, 0, *addresses) + udp
    return b'\0' * 12 + b'\x08\x00' + ip


def capture(frames):
    raw = struct.pack('<IHHIIII', 0xa1b2c3d4, 2, 4, 0, 0, 65535, 1)
    for index, frame in enumerate(frames):
        raw += struct.pack('<IIII', 1700000000, index, len(frame), len(frame)) + frame
    return raw


class NativeProtocolTests(unittest.TestCase):
    def test_actual_wire_links_four_rate_qers_to_pdrs_and_accepted_removal(self):
        raw = (Path(__file__).parent / 'fixtures/native-qos-wire.pcap').read_bytes()
        self.assertEqual(len(raw), 9168)
        # Each request is matched to its reverse transport tuple and sequence;
        # a QER request by itself is not accepted installation evidence.
        messages = decode(raw)
        changes = [m for m in messages if m['type'] == 52]
        self.assertEqual(len(changes), 8)
        self.assertTrue(all(m['accepted'] for m in changes))
        rates, pdr_ids = [], set()
        for message in changes:
            for qer in message['qers']:
                if qer['gbr'] and qer['gbr']['dl_kbps']:
                    rates.append(qer['gbr']['dl_kbps'])
                    refs = [p for p in message['pdrs'] if qer['qer_id'] in p['qer_ids']]
                    pdr_ids.update(p['pdr_id'] for p in refs)
                    self.assertEqual({p['source_interface'] for p in refs}, {0, 1})
                    self.assertEqual(len({p['ue_ipv4'] for p in refs}), 1)
                    self.assertTrue(all(p['flow_descriptions'] == ['permit out ip from 192.168.244.128 to assigned'] for p in refs))
        self.assertEqual(sorted(rates), [2000, 2000, 6000, 6000])
        self.assertEqual({p for m in changes for p in m['removed_pdr_ids']}, pdr_ids)
        # This deployed SMF removes the referencing PDRs, not explicit QER IEs.
        self.assertFalse(any(m['removed_qer_ids'] for m in changes))
        self.assertEqual(hashlib.sha256(raw).hexdigest(), '60b2925499810e1125f607b77f4a627c7a8e310a4df7afc70595474b8f17e905')

    def test_missing_rejected_or_wrong_sequence_ack_does_not_prove_acceptance(self):
        request = packet(52, 7)
        for frames in ([request], [request, packet(53, 7, 64, True)], [request, packet(53, 8, 1, True)]):
            self.assertFalse(decode(capture(frames))[0]['accepted'])
        self.assertTrue(decode(capture([request, packet(53, 7, 1, True)]))[0]['accepted'])

    def test_retransmitted_response_is_one_evidence_item_and_truncation_fails(self):
        frames = [packet(52, 9), packet(53, 9, 1, True), packet(53, 9, 1, True)]
        raw = capture(frames)
        result = decode(raw)
        self.assertEqual(len(result), 2)
        self.assertTrue(result[0]['accepted'])
        with self.assertRaises(ValueError):decode(raw[:-1])

    def test_tc_rates_are_read_as_bits_and_parent_is_not_a_leaf(self):
        rows = native_classes('class htb 1:fffe root rate 10Mbit ceil 10Mbit\n'
            'class htb 1:1 parent 1:fffe rate 6001Kbit ceil 10Mbit\n'
            'class htb 1:102 parent 1:1 prio 0 rate 6Mbit ceil 8Mbit\n')
        self.assertEqual(rows[0]['rate_kbps'], 10000)
        self.assertEqual(sum(r['rate_kbps'] for r in rows if r['parent'] == '1:fffe'), 6001)
        with self.assertRaises(ValueError):native_classes('class htb 1:1 root rate unknown ceil 10Mbit')

    def test_downlink_serializer_does_not_invent_an_uplink_rate(self):
        session = {'body': {'Supi': 'imsi-unit', 'PDUAddress': '192.0.2.2', 'Dnn': 'unit', 'Sst': '1', 'Sd': '010203'}}
        body = NativeBackend.media_request(session, 6000, 8000, 'unit-app', 'http://127.0.0.1/unit')
        component = body['ascReqData']['medComponents']['0']
        self.assertEqual((component['mirBwDl'], component['marBwDl']), ('6000 Kbps', '8000 Kbps'))
        self.assertNotIn('mirBwUl', component);self.assertNotIn('marBwUl', component)
        cap_only = NativeBackend.media_request(session, 0, 4000, 'unit-cap', 'http://127.0.0.1/unit')
        self.assertEqual(cap_only['ascReqData']['medComponents']['0']['mirBwDl'], '0 Kbps')


if __name__ == '__main__':
    unittest.main()
