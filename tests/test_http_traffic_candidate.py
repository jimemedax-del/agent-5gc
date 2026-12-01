"""Payload evidence must not become business labels for unknown/encrypted traffic."""
import io
import struct
import unittest
import zipfile

from services.cnf_functions.common.http_traffic_candidate import MAX_SAMPLE_BYTES, classify_http_payload


def box(kind, content):
    return struct.pack('>I4s', 8 + len(content), kind) + content


class HttpTrafficCandidateTests(unittest.TestCase):
    def test_mp4_requires_structured_video_handler(self):
        header = box(b'ftyp', b'isom\0\0\0\0isom')
        for handler, expected in [(b'vide', 'video'), (b'soun', 'unknown')]:
            payload = header + box(b'moov', box(b'trak', box(b'mdia', box(b'hdlr', b'\0' * 8 + handler))))
            self.assertEqual(classify_http_payload(payload, len(payload))['category'], expected)
        payload = header + box(b'mdat', b'garbage vide text is not a parsed handler')
        self.assertEqual(classify_http_payload(payload, len(payload))['category'], 'unknown')

    def test_zip_transfer_is_not_inferred_to_have_a_large_volume(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive: archive.writestr('a.txt', b'real-file')
        result = classify_http_payload(data.getvalue(), len(data.getvalue()))
        self.assertEqual(result['category'], 'file_transfer')
        self.assertFalse(result['volumeClassInferred'])

    def test_mime_does_not_override_unknown_encrypted_or_invalid_bytes(self):
        for payload in (b'not video', b'\x16\x03\x03encrypted', b'PK\x03\x04truncated', struct.pack('>I4s', 9999, b'moov')):
            self.assertEqual(classify_http_payload(payload, len(payload), 'video/mp4')['category'], 'unknown')

    def test_invalid_capture_bound_and_size_are_rejected(self):
        for sample, size in [(b'123', 2), (b'x' * (MAX_SAMPLE_BYTES + 1), MAX_SAMPLE_BYTES + 1), (b'', True)]:
            with self.assertRaises(ValueError): classify_http_payload(sample, size)


if __name__ == '__main__':
    unittest.main()
