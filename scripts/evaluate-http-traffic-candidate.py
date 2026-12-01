#!/usr/bin/env python3
"""Actual loopback HTTP traffic, two payloads on each of two swapped ports."""
import argparse
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.cnf_functions.common.http_traffic_candidate import MAX_SAMPLE_BYTES, classify_http_payload


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.connection.settimeout(10)
        total = int(self.headers['Content-Length'])
        if not 0 < total <= 16 * 1024 * 1024:
            self.send_error(413); return
        remaining, prefix, digest = total, b'', hashlib.sha256()
        while remaining:
            block = self.rfile.read(min(65536, remaining))
            if not block:
                raise ValueError('Incomplete HTTP body')
            digest.update(block)
            if len(prefix) < MAX_SAMPLE_BYTES:
                prefix += block[:MAX_SAMPLE_BYTES - len(prefix)]
            remaining -= len(block)
        value = classify_http_payload(prefix, total, self.headers.get('Content-Type', ''))
        value['bodySha256'] = digest.hexdigest()
        value['observedPort'] = self.server.server_port
        body = json.dumps(value).encode()
        self.send_response(200); self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--video', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists():
        raise ValueError('Keep prior evidence; select a new output directory')
    video = args.video.read_bytes()
    if len(video) > 16 * 1024 * 1024:
        raise ValueError('This local evaluation uses bounded development samples')
    args.out.mkdir(parents=True)
    archive = args.out / 'transfer.zip'
    with zipfile.ZipFile(archive, 'x', compression=zipfile.ZIP_STORED) as stream:
        # An actual 8 MiB transfer sample. This is a workload parameter, not a size threshold.
        info = zipfile.ZipInfo('payload.bin', date_time=(2026, 11, 19, 0, 0, 0))
        stream.writestr(info, bytes(range(256)) * 32768)
    samples = [('video', video), ('file_transfer', archive.read_bytes())]
    servers, threads, results = [], [], []
    try:
        for _ in range(2):
            server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start(); servers.append(server); threads.append(thread)
        for server, order in zip(servers, [samples, list(reversed(samples))]):
            for expected, payload in order:
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=15)
                try:
                    # Same URL, protocol and MIME for both business samples; only bytes differ.
                    connection.request('POST', '/transfer', body=payload, headers={'Content-Type': 'application/octet-stream'})
                    response = connection.getresponse()
                    if response.status != 200:
                        raise RuntimeError('HTTP sample upload failed')
                    value = json.load(response)
                finally:
                    connection.close()
                passed = value['category'] == expected and value['bodySha256'] == hashlib.sha256(payload).hexdigest()
                results.append({'expected': expected, 'actual': value, 'passed': passed})
    finally:
        for server in servers:
            server.shutdown(); server.server_close()
        for thread in threads:
            thread.join()
    result = {'version': 'r3-http-candidate-evaluation-v1', 'mode': 'loopback_development',
              'clusterChanged': False, 'sameProtocolPathAndMime': True,
              'sampleLabels': 'author_defined_controlled_development_samples', 'results': results,
              'outcome': 'passed' if len(results) == 4 and all(r['passed'] for r in results) else 'failed',
              'limitations': ['Only cleartext HTTP uploads with supported payload structure',
                             'Video metadata beyond the bounded prefix remains unknown',
                             'Archive/file type does not by itself define a large-transfer business',
                             'Not independent classifier accuracy or cluster capability acceptance']}
    (args.out / 'evaluation.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'outcome': result['outcome'], 'flows': len(results), 'ports': [s.server_port for s in servers]}))
    return 0 if result['outcome'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
