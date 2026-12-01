"""Bounded PFCP request/acceptance, IPv4 PDR and QER wire evidence decoding."""
import ipaddress
import struct

from services.cnf_functions.common.traffic_capture import packets, timestamp


def ies(raw):
    offset = 0
    while offset < len(raw):
        if offset + 4 > len(raw):
            raise ValueError('Truncated PFCP IE header')
        kind, size = struct.unpack_from('!HH', raw, offset)
        offset += 4
        if offset + size > len(raw):
            raise ValueError('Truncated PFCP IE body')
        yield kind, raw[offset:offset + size]
        offset += size


def ipv4_udp(link, frame):
    if link == 1:
        if len(frame) < 14:
            raise ValueError('Truncated Ethernet header')
        proto, offset = int.from_bytes(frame[12:14], 'big'), 14
        for _ in range(2):
            if proto not in (0x8100, 0x88a8):
                break
            if offset + 4 > len(frame):
                raise ValueError('Truncated VLAN header')
            proto = int.from_bytes(frame[offset + 2:offset + 4], 'big');offset += 4
        if proto != 0x0800:
            return None
        frame = frame[offset:]
    elif link in (113, 276):
        size, field = (16, 14) if link == 113 else (20, 0)
        if len(frame) < size:
            raise ValueError('Truncated cooked frame')
        if int.from_bytes(frame[field:field + 2], 'big') != 0x0800:
            return None
        frame = frame[size:]
    elif link not in (101, 228):
        raise ValueError('Unsupported PFCP capture link type')
    if len(frame) < 20 or frame[0] >> 4 != 4 or frame[9] != 17:
        return None
    ihl, total = (frame[0] & 15) * 4, int.from_bytes(frame[2:4], 'big')
    if ihl < 20 or total < ihl + 8 or total > len(frame) or int.from_bytes(frame[6:8], 'big') & 0x3fff:
        raise ValueError('Fragmented or truncated IPv4 PFCP observation')
    udp = frame[ihl:total]
    src_port, dst_port, length = struct.unpack_from('!HHH', udp)
    if length < 8 or length > len(udp):
        raise ValueError('Truncated UDP PFCP message')
    if 8805 not in (src_port, dst_port):
        return None
    return {'src_ip': str(ipaddress.ip_address(frame[12:16])), 'dst_ip': str(ipaddress.ip_address(frame[16:20])),
            'src_port': src_port, 'dst_port': dst_port, 'raw': udp[8:length]}


def pdr(value, action):
    result = {'action': action, 'pdr_id': None, 'qer_ids': [], 'ue_ipv4': None,
              'source_interface': None, 'flow_descriptions': []}
    for kind, body in ies(value):
        if kind == 56 and len(body) == 2:
            result['pdr_id'] = int.from_bytes(body, 'big')
        elif kind == 109 and len(body) == 4:
            result['qer_ids'].append(int.from_bytes(body, 'big'))
        elif kind == 2:
            for field, data in ies(body):
                if field == 20 and len(data) == 1:
                    result['source_interface'] = data[0] & 15
                elif field == 93:
                    if not data or not data[0] & 2 or len(data) < 5:
                        raise ValueError('Expected an actual IPv4 UE address in the PDR')
                    result['ue_ipv4'] = str(ipaddress.ip_address(data[1:5]))
                elif field == 23 and data and data[0] & 1:
                    if len(data) < 4:
                        raise ValueError('Truncated SDF filter')
                    size = int.from_bytes(data[2:4], 'big')
                    if 4 + size > len(data):
                        raise ValueError('Truncated SDF flow description')
                    result['flow_descriptions'].append(data[4:4 + size].decode('ascii'))
    return result


def qer(value, action):
    result = {'action': action, 'qer_id': None, 'qfi': None, 'mbr': None, 'gbr': None, 'gate_status': None}
    for kind, body in ies(value):
        if kind == 109 and len(body) == 4:
            result['qer_id'] = int.from_bytes(body, 'big')
        elif kind == 124 and len(body) == 1:
            result['qfi'] = body[0] & 63
        elif kind in (26, 27):
            if len(body) != 10:
                raise ValueError('Invalid PFCP QER rate field')
            result['mbr' if kind == 26 else 'gbr'] = {'ul_kbps': int.from_bytes(body[:5], 'big'), 'dl_kbps': int.from_bytes(body[5:], 'big')}
        elif kind == 25 and len(body) == 1:
            result['gate_status'] = body[0]
    return result


def decode(raw):
    messages, seen = [], set()
    for at, link, frame, truncated in packets(raw):
        udp = ipv4_udp(link, frame)
        if udp is None:
            continue
        if truncated:
            raise ValueError('Snap-truncated PFCP packet')
        body = udp.pop('raw')
        if len(body) < 8 or body[0] >> 5 != 1:
            raise ValueError('Invalid PFCP header/version')
        size = int.from_bytes(body[2:4], 'big') + 4
        header = 16 if body[0] & 1 else 8
        if size != len(body) or size < header:
            raise ValueError('Truncated or concatenated PFCP message')
        sequence = int.from_bytes(body[12:15] if header == 16 else body[4:7], 'big')
        identity = (*udp.values(), body)
        if identity in seen:
            continue
        seen.add(identity)
        msg = {**udp, 'type': body[1], 'sequence': sequence,
            'seid': int.from_bytes(body[4:12], 'big') if header == 16 else None,
            'observed_at': timestamp(at), 'cause': None, 'pdrs': [], 'qers': [], 'removed_qer_ids': [], 'removed_pdr_ids': []}
        for kind, value in ies(body[header:]):
            if kind in (1, 9):
                msg['pdrs'].append(pdr(value, 'create' if kind == 1 else 'update'))
            elif kind in (7, 14):
                msg['qers'].append(qer(value, 'create' if kind == 7 else 'update'))
            elif kind == 18:
                msg['removed_qer_ids'].extend(int.from_bytes(v, 'big') for k, v in ies(value) if k == 109)
            elif kind == 15:
                msg['removed_pdr_ids'].extend(int.from_bytes(v, 'big') for k, v in ies(value) if k == 56)
            elif kind == 19 and value:
                msg['cause'] = value[0]
        messages.append(msg)
    for request in messages:
        if request['type'] != 52:
            continue
        matches = [m for m in messages if m['type'] == 53 and m['sequence'] == request['sequence']
            and m['src_ip'] == request['dst_ip'] and m['dst_ip'] == request['src_ip']
            and m['src_port'] == request['dst_port'] and m['dst_port'] == request['src_port']]
        request['response'] = matches[0] if len(matches) == 1 else None
        request['accepted'] = len(matches) == 1 and matches[0]['cause'] == 1
    return messages
