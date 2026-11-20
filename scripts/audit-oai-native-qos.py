#!/usr/bin/env python3
"""Independently reconcile R3 receiver JSON, PFCP QER/PDR wire data and native classes."""
import argparse
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import struct


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def tlvs(data):
    offset = 0
    while offset + 4 <= len(data):
        kind, size = struct.unpack('!HH', data[offset:offset + 4]); offset += 4
        if offset + size > len(data):
            raise ValueError('Truncated PFCP IE')
        yield kind, data[offset:offset + size]
        offset += size
    if offset != len(data):
        raise ValueError('Trailing PFCP IE bytes')


def wire_qers(path):
    raw = path.read_bytes()
    if raw[:4] not in [bytes.fromhex('d4c3b2a1'), bytes.fromhex('a1b2c3d4')]:
        raise ValueError('Expected tcpdump microsecond PCAP')
    endian = '<' if raw[:4] == bytes.fromhex('d4c3b2a1') else '>'
    if struct.unpack(endian + 'I', raw[20:24])[0] != 1:
        raise ValueError('Expected Ethernet capture inside the UPF Pod')
    offset = 24
    result = []
    while offset + 16 <= len(raw):
        seconds, micros, size, _ = struct.unpack(endian + 'IIII', raw[offset:offset + 16])
        offset += 16
        frame = raw[offset:offset + size]; offset += size
        if len(frame) != size:
            raise ValueError('Truncated captured frame')
        if frame[12:14] != b'\x08\x00':
            continue
        packet = frame[14:]
        if packet[9] != 17:
            continue
        udp = packet[(packet[0] & 15) * 4:]
        if 8805 not in struct.unpack('!HH', udp[:4]):
            continue
        data = udp[8:int.from_bytes(udp[4:6], 'big')]
        if len(data) < 8 or data[1] != 52:
            continue
        header = 16 if data[0] & 1 else 8
        seid = int.from_bytes(data[4:12], 'big') if header == 16 else None
        rows = list(tlvs(data[header:4 + int.from_bytes(data[2:4], 'big')]))
        refs = []
        for kind, value in rows:
            if kind not in [1, 9]:
                continue
            pdr = {'ueIp': None, 'qerIds': [], 'pdrId': None}
            for field, body in tlvs(value):
                if field == 56:
                    pdr['pdrId'] = int.from_bytes(body, 'big')
                elif field == 109:
                    pdr['qerIds'].append(int.from_bytes(body, 'big'))
                elif field == 2:
                    for inner, payload in tlvs(body):
                        if inner == 93:
                            if not payload[0] & 2:
                                raise ValueError('Expected an IPv4 UE address IE')
                            pdr['ueIp'] = str(ipaddress.ip_address(payload[1:5]))
            refs.append(pdr)
        for kind, value in rows:
            if kind not in [7, 14]:
                continue
            qer = {'seid': seid, 'at': seconds + micros / 1e6, 'qerId': None,
                   'qfi': None, 'mbr': None, 'gbr': None}
            for field, body in tlvs(value):
                if field == 109:
                    qer['qerId'] = int.from_bytes(body, 'big')
                elif field == 124:
                    qer['qfi'] = body[0] & 63
                elif field in [26, 27]:
                    qer['mbr' if field == 26 else 'gbr'] = {
                        'ulKbps': int.from_bytes(body[:5], 'big'),
                        'dlKbps': int.from_bytes(body[5:10], 'big')}
            qer['pdrRefs'] = [p for p in refs if qer['qerId'] in p['qerIds']]
            result.append(qer)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--post-observation', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    initial = read(args.run / 'initial-public.json')
    observed = read(args.post_observation)
    qers = wire_qers(args.run / 'pfcp.pcap')
    expected = {'baseline': None, 'gbr-6-2': {'ue1': 6, 'ue2': 2},
                'gbr-2-6': {'ue1': 2, 'ue2': 6}, 'withdrawn': None}
    checks = {'wireQerAndPdrBinding': True, 'receiverWindowsReconciled': True,
              'nativeClassRatesAndCounters': True, 'requestedGbrObservedInEveryRound': True,
              'nativeGbrClassesWithdrawn': True, 'priorityRolesReversed': True,
              'podIdentitiesStable': initial['podIdentity'] == observed['podIdentity']}
    rates = {}
    for ue in ['ue1', 'ue2']:
        address = initial['sessions'][ue]['ip']
        selected = [q for q in qers if q['gbr'] and any(p['ueIp'] == address for p in q['pdrRefs'])]
        wanted = [6000, 2000] if ue == 'ue1' else [2000, 6000]
        checks['wireQerAndPdrBinding'] &= len(selected) == 2 and [
            q['gbr']['dlKbps'] for q in selected] == wanted and all(
                q['mbr']['dlKbps'] == 8000 and len(q['pdrRefs']) == 2 for q in selected)
    for phase, targets in expected.items():
        rows = sorted((args.run / phase).glob('round-*.json'))
        if len(rows) != 3:
            raise ValueError('Expected three complete rounds per phase')
        values = {'ue1': [], 'ue2': []}
        for path in rows:
            record = read(path)
            classes = record['nativeClasses']
            checks['nativeClassRatesAndCounters'] &= 'class htb 1:fffe root rate 10Mbit ceil 10Mbit' in classes
            if targets is None:
                nonroot = re.findall(r'^class htb (?!1:fffe)(\S+).*? rate (\S+)', classes, re.M)
                checks['nativeGbrClassesWithdrawn'] &= len(nonroot) == 4 and all(r == '1Kbit' for _, r in nonroot)
            for flow in record['flows']:
                ue, value = flow['ue'], flow['iperf']
                receipt = value['end']['sum_received']
                intervals = [i['sum'] for i in value['intervals']]
                checks['receiverWindowsReconciled'] &= (
                    value['start']['test_start']['omit'] == 0 and value['start']['test_start']['reverse'] == 1
                    and value['start']['connected'][0]['local_host'] == initial['sessions'][ue]['ip']
                    and all(not i.get('omitted', False) for i in intervals)
                    and sum(i['bytes'] for i in intervals) == receipt['bytes']
                    and abs(sum(i['seconds'] for i in intervals) - receipt['seconds']) < 0.001
                    and abs(receipt['bytes'] * 8 / receipt['seconds'] - receipt['bits_per_second']) < 1)
                mbps = receipt['bits_per_second'] / 1e6
                values[ue].append(mbps)
                if targets:
                    checks['requestedGbrObservedInEveryRound'] &= mbps >= targets[ue]
                    address = initial['sessions'][ue]['ip']
                    seid = next(q['seid'] for q in qers if any(p['ueIp'] == address for p in q['pdrRefs']))
                    blocks = [b for b in classes.split('\n\n') if re.search(
                        r'parent 1:' + format(seid, 'x') + r'(?: leaf \S+)? prio 0 rate ' + str(targets[ue]) + r'Mbit ceil 8Mbit', b)]
                    checks['nativeClassRatesAndCounters'] &= len(blocks) == 1 and bool(re.search(r'Sent [1-9]\d* bytes [1-9]\d* pkt', blocks[0]))
        rates[phase] = {ue: {'min': min(v), 'mean': sum(v) / len(v), 'max': max(v)} for ue, v in values.items()}
    checks['priorityRolesReversed'] = (rates['gbr-6-2']['ue1']['min'] > rates['gbr-6-2']['ue2']['max']
                                      and rates['gbr-2-6']['ue2']['min'] > rates['gbr-2-6']['ue1']['max'])
    result = {'version': 'r3-oai-native-qos-audit-v1', 'acceptedForBoundedDownlinkExperiment': all(checks.values()),
              'checks': checks, 'receivedMbps': rates, 'wireQers': qers,
              'scope': {'ues': 2, 'tcpDownlinkWindows': 24, 'sharedCapacityMbps': 10,
                        'patchedCandidate': True, 'policyReplacement': 'delete_then_create',
                        'radioSlaVerified': False, 'inPlacePatchVerified': False, 'formalTwoGatesEvaluated': False},
              'evidenceSha256': {str(p.relative_to(args.run)): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in sorted(args.run.rglob('*')) if p.is_file()}}
    with args.out.open('x', encoding='utf-8') as f:
        json.dump(result, f, indent=2, allow_nan=False)
    print(json.dumps({'accepted': result['acceptedForBoundedDownlinkExperiment'], 'checks': checks, 'receivedMbps': rates}))
    return 0 if result['acceptedForBoundedDownlinkExperiment'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
