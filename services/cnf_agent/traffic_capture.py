"""Bounded classic-PCAP IPv4/TCP capture decoding for the R3 identifier.

Flow identity is scoped to a capture and an observed SYN generation. A tuple
without its opening SYN is not promoted to a known connection. No business or
session identity is inferred from addresses, ports or supplied task labels.
"""
from datetime import datetime, timezone
import hashlib
import ipaddress
import struct

MAX_CAPTURE_BYTES = 64 * 1024 * 1024
MAX_STREAM_BYTES = 2 * 1024 * 1024
MAX_FLOWS = 512
MAX_PACKETS = 200_000


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def reference(value):
    import json
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


def packets(data):
    if not isinstance(data, bytes) or not 24 <= len(data) <= MAX_CAPTURE_BYTES:
        raise ValueError('Expected a bounded classic PCAP capture')
    formats = {b'\xd4\xc3\xb2\xa1': ('<', 1_000_000), b'\xa1\xb2\xc3\xd4': ('>', 1_000_000),
               b'\x4d\x3c\xb2\xa1': ('<', 1_000_000_000), b'\xa1\xb2\x3c\x4d': ('>', 1_000_000_000)}
    if data[:4] not in formats:
        raise ValueError('Unsupported capture format; provide classic PCAP, not PCAPNG')
    order, scale = formats[data[:4]]
    major, minor, _, _, snaplen, linktype = struct.unpack_from(order + 'HHIIII', data, 4)
    if (major, minor) != (2, 4) or not snaplen or linktype not in (1, 101, 113, 228, 276):
        raise ValueError('Unsupported PCAP version or link type')
    offset = 24
    count = 0
    while offset < len(data):
        count += 1
        if count > MAX_PACKETS:
            raise ValueError('Capture exceeds registered packet bound')
        if offset + 16 > len(data):
            raise ValueError('Truncated PCAP packet header')
        seconds, fraction, captured, original = struct.unpack_from(order + 'IIII', data, offset)
        offset += 16
        if fraction >= scale or captured > snaplen or captured > original or offset + captured > len(data):
            raise ValueError('Invalid or truncated PCAP packet')
        frame = data[offset:offset + captured]
        offset += captured
        yield seconds + fraction / scale, linktype, frame, captured < original


def tcp_packet(linktype, frame):
    if linktype == 1:
        if len(frame) < 14:
            raise ValueError('Truncated Ethernet frame')
        protocol = struct.unpack_from('>H', frame, 12)[0]
        offset = 14
        for _ in range(2):
            if protocol not in (0x8100, 0x88A8):
                break
            if len(frame) < offset + 4:
                raise ValueError('Truncated VLAN frame')
            protocol = struct.unpack_from('>H', frame, offset + 2)[0]
            offset += 4
        if protocol != 0x0800:
            return None
        frame = frame[offset:]
    elif linktype in (113, 276):
        header, field = (16, 14) if linktype == 113 else (20, 0)
        if len(frame) < header:
            raise ValueError('Truncated Linux cooked frame')
        if struct.unpack_from('>H', frame, field)[0] != 0x0800:
            return None
        frame = frame[header:]
    if not frame or frame[0] >> 4 != 4:
        return None
    if len(frame) < 20:
        raise ValueError('Truncated IPv4 header')
    header = (frame[0] & 15) * 4
    total, fragment = struct.unpack_from('>H', frame, 2)[0], struct.unpack_from('>H', frame, 6)[0]
    if header < 20 or total < header or len(frame) < header:
        raise ValueError('Invalid IPv4 packet length')
    if frame[9] != 6:
        return None
    if fragment & 0x3FFF:
        raise ValueError('IPv4 fragmentation is outside the registered TCP capture scope')
    if len(frame) < total:
        raise ValueError('TCP packet truncated by capture snap length')
    tcp = frame[header:total]
    if len(tcp) < 20 or (tcp[12] >> 4) * 4 < 20 or (tcp[12] >> 4) * 4 > len(tcp):
        raise ValueError('Invalid TCP header')
    src, dst, seq = struct.unpack_from('>HHI', tcp)
    return {'tuple': ('TCP', str(ipaddress.IPv4Address(frame[12:16])),
                      str(ipaddress.IPv4Address(frame[16:20])), src, dst),
            'sequence': seq, 'flags': tcp[13], 'payload': tcp[(tcp[12] >> 4) * 4:]}


def reverse(key):
    protocol, src, dst, sport, dport = key
    return protocol, dst, src, dport, sport


def reassemble(segments):
    """Return the contiguous observed prefix; conflicting retransmits are faults."""
    result = bytearray()
    gap = False
    for start, payload in sorted(segments, key=lambda item: item[0]):
        if start > len(result):
            gap = True
            break
        overlap = min(len(payload), len(result) - start)
        if result[start:start + overlap] != payload[:overlap]:
            raise ValueError('Conflicting TCP retransmission bytes')
        result.extend(payload[overlap:MAX_STREAM_BYTES - start])
    return bytes(result), gap


def decode_capture(data, point_ref):
    capture_hash = hashlib.sha256(data).hexdigest()
    connections, index, unresolved = [], {}, []
    start = end = None
    for at, linktype, frame, truncated in packets(data):
        start = at if start is None else min(start, at)
        end = at if end is None else max(end, at)
        packet = tcp_packet(linktype, frame)
        if packet is None:
            continue
        if truncated:
            raise ValueError('Snap-truncated TCP capture is not a complete packet observation')
        key, flags, seq = packet['tuple'], packet['flags'], packet['sequence']
        opening = bool(flags & 2 and not flags & 16)
        current = index.get(key)
        if opening and (current is None or current['syn'] != seq or current['closed'] or current['finished']):
            if len(connections) >= MAX_FLOWS:
                raise ValueError('Capture exceeds registered connection bound')
            current = {'tuple': key, 'syn': seq, 'first': at, 'last': at,
                       'bases': {key: (seq + 1) & 0xFFFFFFFF}, 'segments': {key: []},
                       'closed': False, 'finished': set(), 'truncated_prefix': False}
            connections.append(current)
            index[key] = index[reverse(key)] = current
        if current is None:
            unresolved.append({'at': timestamp(at), 'reason': 'opening_syn_not_observed'})
            continue
        current['last'] = max(current['last'], at)
        current['first'] = min(current['first'], at)
        if flags & 2:
            current['bases'][key] = (seq + 1) & 0xFFFFFFFF
            current['segments'].setdefault(key, [])
        if packet['payload']:
            if key not in current['bases']:
                unresolved.append({'at': timestamp(at), 'reason': 'direction_syn_not_observed'})
                continue
            offset = ((seq + bool(flags & 2)) - current['bases'][key]) & 0xFFFFFFFF
            if offset >= MAX_STREAM_BYTES:
                current['truncated_prefix'] = True
            else:
                current['segments'][key].append((offset, packet['payload'][:MAX_STREAM_BYTES - offset]))
        # FIN closes one direction only. RST closes the connection immediately.
        if flags & 4:
            current['closed'] = True
        if flags & 1:
            current['finished'].add(key)
    for item in connections:
        item['flow_id'] = 'capture-flow-' + reference({'capture': capture_hash, 'point_ref': point_ref,
            'tuple': item['tuple'], 'syn': item['syn'], 'first': item['first']}).split(':')[1]
        item['streams'] = {key: reassemble(parts) for key, parts in item.pop('segments').items()}
    return {'sha256': capture_hash, 'start_at': timestamp(start) if start is not None else None,
            'end_at': timestamp(end) if end is not None else None,
            'connections': connections, 'unresolved': unresolved}


def http_bodies(stream):
    """Read framed HTTP/1 messages; headers never supply a business category."""
    bodies, offset = [], 0
    while offset < len(stream):
        if stream[offset:offset + 2] == b'\x16\x03':
            return [(stream[offset:], 'encrypted')]
        end = stream.find(b'\r\n\r\n', offset, offset + 65536)
        if end < 0:
            break
        lines = stream[offset:end].split(b'\r\n')
        first = lines[0].split(b' ')
        if not (lines[0].startswith(b'HTTP/1.') or len(first) == 3 and first[-1].startswith(b'HTTP/1.')):
            break
        headers = {}
        for line in lines[1:]:
            key, separator, value = line.partition(b':')
            if not separator or key.lower() in headers:
                raise ValueError('Malformed or ambiguous HTTP headers')
            headers[key.lower()] = value.strip()
        begin = end + 4
        if b'transfer-encoding' in headers:
            if headers[b'transfer-encoding'].lower() != b'chunked' or b'content-length' in headers:
                raise ValueError('Unsupported or ambiguous HTTP body framing')
            chunked, cursor = bytearray(), begin
            while True:
                line_end = stream.find(b'\r\n', cursor)
                if line_end < 0:
                    return bodies + [(bytes(chunked), 'incomplete_chunked')]
                try:
                    size = int(stream[cursor:line_end].split(b';')[0], 16)
                except ValueError:
                    raise ValueError('Malformed HTTP chunk size') from None
                if size < 0:
                    raise ValueError('Negative HTTP chunk size')
                cursor = line_end + 2
                if size == 0:
                    trailer_end = cursor + 2 if stream[cursor:cursor + 2] == b'\r\n' else stream.find(b'\r\n\r\n', cursor) + 4
                    if trailer_end < cursor + 2:
                        return bodies + [(bytes(chunked), 'incomplete_chunked')]
                    offset = trailer_end
                    break
                if cursor + size + 2 > len(stream):
                    return bodies + [(bytes(chunked) + stream[cursor:cursor + size], 'incomplete_chunked')]
                if stream[cursor + size:cursor + size + 2] != b'\r\n':
                    raise ValueError('Malformed HTTP chunk terminator')
                chunked.extend(stream[cursor:cursor + size])
                cursor += size + 2
            bodies.append((bytes(chunked), 'chunked'))
        elif b'content-length' in headers:
            length = headers[b'content-length']
            if not length.isdigit():
                raise ValueError('Invalid HTTP Content-Length')
            length = int(length)
            bodies.append((stream[begin:min(begin + length, len(stream))],
                           'content_length' if begin + length <= len(stream) else 'incomplete_content_length'))
            offset = begin + length
        else:
            # A response without a declared length is bounded by connection close.
            if lines[0].startswith(b'HTTP/1.'):
                bodies.append((stream[begin:], 'observed_close_delimited_prefix'))
                break
            offset = begin
    return bodies
