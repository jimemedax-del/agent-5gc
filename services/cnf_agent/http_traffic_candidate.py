"""Candidate cleartext HTTP traffic classifier for controlled R3 samples.

Classification reads observed payload structure, not destination ports, URLs or
filenames. File-transfer evidence does not by itself define a 'large' workload.
Encrypted, incomplete and unsupported samples remain unknown. This prototype is
not an approved replacement for an independently evaluated classifier engine.
"""
import hashlib
import struct

MAX_SAMPLE_BYTES = 1024 * 1024


def boxes(data, start=0, end=None):
    end = len(data) if end is None else end
    while start + 8 <= end:
        size, kind = struct.unpack_from('>I4s', data, start)
        header = 8
        if size == 1:
            if start + 16 > end:
                return
            size = struct.unpack_from('>Q', data, start + 8)[0]; header = 16
        if size == 0:
            size = end - start
        if size < header or start + size > end:
            return
        yield kind, start + header, start + size
        start += size


def has_video_handler(data):
    # Decode the MP4 box hierarchy, not a loose search for a word in file bytes.
    def search(start, end, depth):
        if depth > 4:
            return False
        for kind, begin, finish in boxes(data, start, end):
            if kind == b'hdlr' and finish - begin >= 12 and data[begin + 8:begin + 12] == b'vide':
                return True
            if kind in (b'moov', b'trak', b'mdia') and search(begin, finish, depth + 1):
                return True
        return False
    top = list(boxes(data))
    return any(kind == b'ftyp' for kind, _, _ in top) and search(0, len(data), 0)


def zip_local_header(data):
    if len(data) < 30:
        return False
    fields = struct.unpack_from('<4s5H3I2H', data)
    signature, version, flags, method = fields[:4]
    name_length, extra_length = fields[-2:]
    return (signature == b'PK\x03\x04' and version <= 63 and not flags & 1
            and method in (0, 8) and 0 < name_length <= 4096
            and 30 + name_length + extra_length <= len(data))


def classify_http_payload(prefix, body_bytes, content_type='application/octet-stream'):
    if not isinstance(prefix, bytes) or len(prefix) > MAX_SAMPLE_BYTES:
        raise ValueError('Provide a bounded observed byte sample')
    if type(body_bytes) is not int or body_bytes < len(prefix):
        raise ValueError('Observed body size must cover the captured prefix')
    category, reason = 'unknown', 'unsupported_or_incomplete_payload'
    if prefix.startswith(b'\x16\x03'):
        reason = 'encrypted_payload_not_inferred'
    elif has_video_handler(prefix):
        category, reason = 'video', 'mp4_container_with_video_handler'
    elif zip_local_header(prefix):
        category, reason = 'file_transfer', 'zip_archive_structure'
    return {'version': 'r3-http-identification-candidate-v1', 'category': category,
            'reason': reason, 'observedBodyBytes': body_bytes, 'sampleBytes': len(prefix),
            'sampleSha256': hashlib.sha256(prefix).hexdigest(), 'observedContentType': content_type,
            'engineStatus': 'candidate_not_frozen', 'classificationFromPorts': False,
            'volumeClassInferred': False, 'encryptedTrafficSupported': False}
