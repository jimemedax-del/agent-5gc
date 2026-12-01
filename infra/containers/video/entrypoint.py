#!/usr/bin/env python3
"""R3 边缘视频处理（video_process）容器化启动入口。

零侵入复用 services.cnf_functions.video.video_function / media_tools 核心转码与契约逻辑，
适配容器内 0.0.0.0 双端口监听、CIDR 网关准入、K8s 资源配额及 Downward API 元数据。
"""

from __future__ import annotations

from contextlib import closing
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import socket
import threading
from urllib.parse import urlsplit
from uuid import uuid4

from services.cnf_functions.common.function_host import private_record
from services.cnf_functions.common.function_instance import RecordStore, now
from services.cnf_functions.common.function_json import parse_json
from services.cnf_functions.common.function_mutations import MutatingFunctionInstance
from services.cnf_functions.video.media_tools import MediaTools
from services.cnf_functions.common.traffic_capture import reference
from services.cnf_functions.video.video_function import VideoFunction
from services.cnf_functions.video.video_profile import register


def _pod_runtime(store: RecordStore, implementation_ref: str) -> tuple[dict, list[dict]]:
    """构造 k8s_pod 运行时绑定证据与节点绑定。"""
    pod_info = {
        'version': 'r3-k8s-pod-runtime-v1',
        'pod_name': os.environ.get('POD_NAME') or socket.gethostname(),
        'pod_namespace': os.environ.get('POD_NAMESPACE', 'r3-functions'),
        'pod_ip': os.environ.get('POD_IP', '127.0.0.1'),
        'node_name': os.environ.get('NODE_NAME', 'unknown'),
        'pid': os.getpid(),
        'implementation_ref': implementation_ref,
        'recorded_at': now(),
    }
    record = store.put(pod_info)
    runtime = {
        'type': 'k8s_pod',
        'pod_name': pod_info['pod_name'],
        'pod_namespace': pod_info['pod_namespace'],
        'pod_ip': pod_info['pod_ip'],
        'node_name': pod_info['node_name'],
        'worker_ref': record['ref'],
    }
    node_bindings = [{'name': pod_info['node_name']}] if pod_info['node_name'] != 'unknown' else []
    return runtime, [record], node_bindings


def _ip_allowed(peer_ip: str, networks: list[ipaddress._BaseNetwork]) -> bool:
    try:
        addr = ipaddress.ip_address(peer_ip)
    except ValueError:
        return False
    return any(addr in net for net in networks)


def main() -> None:
    spec = json.loads(Path('/app/config.json').read_text(encoding='utf-8'))
    settings = dict(spec['settings'])
    state_dir = Path(os.environ.get('R3_STATE_DIR', '/var/lib/r3-video'))
    state_dir.mkdir(parents=True, exist_ok=True)
    instance_id = os.environ.get('R3_INSTANCE_ID') or os.environ.get('POD_NAME') or spec['default_instance_id']
    bind_host = os.environ.get('R3_BIND_HOST', '0.0.0.0')
    control_port = int(os.environ.get('R3_CONTROL_PORT', str(settings['control_port'])))
    data_port = int(os.environ.get('R3_DATA_PORT', str(settings['data_port'])))
    advertised_ip = os.environ.get('R3_ADVERTISE_HOST') or os.environ.get('POD_IP', '127.0.0.1')
    ffmpeg_bin = os.environ.get('R3_FFMPEG_BIN', '/usr/local/bin/ffmpeg')
    ffprobe_bin = os.environ.get('R3_FFPROBE_BIN', '/usr/local/bin/ffprobe')

    # 对齐 video_profile.register 所需的字段结构
    profile_settings = {
        'version': settings['version'],
        'data_address': advertised_ip,
        'data_port': data_port,
        'control_port': control_port,
        'location': settings['location'],
        'gateway_addresses': settings['gateway_networks'],
        'worker_limits': settings['worker_limits'],
        'max_media_bytes': settings['max_media_bytes'],
        'tool_timeout_seconds': settings['tool_timeout_seconds'],
        'processing': settings['processing'],
    }
    gateway_nets = [ipaddress.ip_network(cidr, strict=False) for cidr in settings['gateway_networks']]

    store = RecordStore(state_dir)
    tools = MediaTools(
        ffmpeg_bin,
        ffprobe_bin,
        timeout_seconds=settings['tool_timeout_seconds'],
        max_output_bytes=settings['max_media_bytes'],
    )
    identities = tools.identity()
    profile = register(store, instance_id, profile_settings, identities)
    runtime, identity_records, node_bindings = _pod_runtime(store, profile['implementation_ref'])

    # K8s 原生 cgroups 资源限额记录
    guards = private_record(store, 'r3-k8s-pod-limits-v1', {
        'worker_ref': runtime['worker_ref'],
        'limits': settings['worker_limits'],
        'enforced_by': 'kubernetes_pod_resources',
        'observed_at': now(),
    }, [runtime['worker_ref']])

    handler = VideoFunction(store, instance_id, profile, tools, profile_settings, runtime, node_bindings)
    function = MutatingFunctionInstance(store, profile['implementation_ref'], 'video_process', handler)

    with closing(store.connect()) as db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS video_ingress(event_id TEXT PRIMARY KEY, record_ref TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS video_access(slot_id TEXT PRIMARY KEY, service_id TEXT NOT NULL,
                credential_hash TEXT NOT NULL, endpoint_ref TEXT NOT NULL, binding_ref TEXT NOT NULL, generation_ref TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS video_delivery_events(event_id TEXT PRIMARY KEY, record_ref TEXT NOT NULL);
        ''')
        db.commit()

    endpoint = {
        'instance_id': instance_id,
        'location': settings['location'],
        'protocol': 'HTTP',
        'address': advertised_ip,
        'port': data_port,
        'runtime_bindings': [runtime],
        'state': 'ready',
        'observed_at': now(),
        'evidence_refs': [runtime['worker_ref'], guards['ref']],
    }
    endpoint_ref = 'r3:http-target-endpoint:' + reference(endpoint).split(':')[1]
    target = store.bind(endpoint_ref, {
        'version': 'r3-http-target-endpoint-v1',
        'schema': {
            'type': 'object',
            'properties': {
                'endpoint': {'const': endpoint},
                'http': {'const': {'path': '/payload', 'generation_ref': runtime['worker_ref']}},
            },
            'required': ['endpoint', 'http'],
            'additionalProperties': False,
        },
        'content': {'endpoint': endpoint, 'http': {'path': '/payload', 'generation_ref': runtime['worker_ref']}},
        'evidence_refs': [runtime['worker_ref'], guards['ref']],
    })
    records = [store.get(profile['implementation_ref']), *identity_records, guards, target]

    class Replies(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code: int, value, *, binary: bool = False, event_id: str | None = None) -> None:
            raw = value if binary else json.dumps(value, allow_nan=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'video/mp4' if binary else 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Connection', 'close')
            if event_id:
                self.send_header('X-R3-Delivery-Event', event_id)
            self.end_headers()
            self.wfile.write(raw)

        def read_body(self, maximum: int) -> bytes:
            self.connection.settimeout(20)
            lengths = self.headers.get_all('Content-Length', [])
            if self.headers.get('Transfer-Encoding') or len(lengths) != 1:
                raise ValueError('Unsupported request framing')
            length = int(lengths[0])
            if not 0 < length <= maximum:
                raise ValueError('Request exceeds its bounded input scope')
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError('Incomplete input')
            return raw

    class DataHandler(Replies):
        def do_GET(self) -> None:
            if self.path == '/healthz':
                self.reply(200, {'endpoint_ref': endpoint_ref, 'generation_ref': runtime['worker_ref']})
            elif self.path == '/descriptor':
                self.reply(200, {'target': target, 'records': records})
            elif re.fullmatch('/outputs/[a-f0-9]{32}', self.path):
                self._serve_output(self.path.rsplit('/', 1)[1])
            else:
                self.reply(404, {'error': 'Unknown media endpoint'})

        def _serve_output(self, slot_id: str) -> None:
            self.connection.settimeout(20)
            credential = self.headers.get('X-R3-Business-Credential', '')
            if not re.fullmatch('[a-f0-9]{64}', credential):
                self.reply(401, {'error': 'Business output credential is required'})
                return
            with closing(store.connect()) as db:
                access = db.execute(
                    'SELECT service_id,credential_hash,endpoint_ref,binding_ref,generation_ref '
                    'FROM video_access WHERE slot_id=?',
                    (slot_id,),
                ).fetchone()
            if not access or access[1] != hashlib.sha256(credential.encode()).hexdigest() or access[4] != runtime['worker_ref']:
                self.reply(401, {'error': 'Output credential or worker generation differs'})
                return
            planned = store.get(access[2], 'r3-video-output-endpoint-v1')['content']
            with closing(store.connect()) as db:
                row = db.execute('SELECT media_ref FROM video_outputs WHERE slot_ref=?', (planned['slot_ref'],)).fetchone()
            if not row or row[0] is None:
                self.reply(409, {'error': 'Output is not yet fully verified and published'})
                return
            media = store.get(row[0], 'r3-video-media-v1')['content']
            if media['service_id'] != access[0] or media['output_slot_ref'] != planned['slot_ref'] or media['partial']:
                self.reply(409, {'error': 'Output ownership or completeness differs'})
                return
            raw = store.read_blob(media['blob_ref'], settings['max_media_bytes'])
            event_id = uuid4().hex
            event = private_record(store, 'r3-video-output-send-v1', {
                'event_id': event_id,
                'output_media_ref': row[0],
                'endpoint_ref': access[2],
                'binding_ref': access[3],
                'service_id': access[0],
                'generation_ref': runtime['worker_ref'],
                'sha256': media['sha256'],
                'bytes': len(raw),
                'peer': list(self.client_address),
                'local': list(self.connection.getsockname()),
                'observed_at': now(),
                'business_receipt_asserted': False,
            }, [row[0], access[2]])
            with closing(store.connect()) as db:
                db.execute('INSERT INTO video_delivery_events VALUES(?,?)', (event_id, event['ref']))
                db.commit()
            self.reply(200, raw, binary=True, event_id=event_id)

        def do_POST(self) -> None:
            event_id = self.headers.get('X-R3-Transfer-Id', '')
            if (
                self.path != '/payload'
                or not _ip_allowed(self.client_address[0], gateway_nets)
                or not re.fullmatch('[a-f0-9]{32}', event_id)
            ):
                self.reply(403, {'error': 'Use the registered ingress source and transfer identity'})
                return
            try:
                raw = self.read_body(settings['max_media_bytes'])
                blob_ref = store.blob(raw)
                with closing(store.connect()) as db:
                    old = db.execute('SELECT record_ref FROM video_ingress WHERE event_id=?', (event_id,)).fetchone()
                if old:
                    ingress = store.get(old[0], 'r3-video-ingress-v1')
                    if ingress['content']['worker_ref'] != runtime['worker_ref'] or ingress['content']['blob_ref'] != blob_ref:
                        raise ValueError('Transfer identity is already bound to another input or worker generation')
                else:
                    ingress = private_record(store, 'r3-video-ingress-v1', {
                        'event_id': event_id,
                        'blob_ref': blob_ref,
                        'sha256': hashlib.sha256(raw).hexdigest(),
                        'bytes': len(raw),
                        'worker_ref': runtime['worker_ref'],
                        'peer': list(self.client_address),
                        'local': list(self.connection.getsockname()),
                        'observed_at': now(),
                    })
                    with closing(store.connect()) as db:
                        db.execute('INSERT INTO video_ingress VALUES(?,?)', (event_id, ingress['ref']))
                        db.commit()
                self.reply(200, {
                    'version': 'r3-video-ingress-receipt-v1',
                    'ingress_ref': ingress['ref'],
                    'event_id': event_id,
                    'blob_ref': blob_ref,
                    'received_bytes': len(raw),
                    'sha256': hashlib.sha256(raw).hexdigest(),
                })
            except (OSError, ValueError) as exc:
                self.reply(400, {'error': str(exc)})

    data_srv = ThreadingHTTPServer((bind_host, data_port), DataHandler)
    data_srv.daemon_threads = True
    data_thread = threading.Thread(target=data_srv.serve_forever, daemon=True)
    data_thread.start()

    def health_payload() -> dict:
        return {
            'instance': {
                'instance_id': instance_id,
                'function_id': 'edge-video-processing',
                'implementation_ref': profile['implementation_ref'],
                'configuration_ref': profile['configuration_ref'],
                'runtime_bindings': [runtime],
                'node_bindings': node_bindings,
                'state': 'ready' if data_thread.is_alive() else 'not_ready',
                'observed_at': now(),
                'evidence_refs': [guards['ref']],
            },
            'profile': profile,
            'target': target,
            'generation_ref': runtime['worker_ref'],
            'worker_limits': guards,
            'data_address': advertised_ip,
            'data_port': data_port,
        }

    class ControlHandler(Replies):
        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path == '/healthz':
                self.reply(200, health_payload())
            elif path.startswith('/records/'):
                try:
                    self.reply(200, store.get(path.removeprefix('/records/')))
                except ValueError:
                    self.reply(404, {'error': 'Unknown immutable record'})
            elif path.startswith('/events/'):
                event_id = path.rsplit('/', 1)[1]
                with closing(store.connect()) as db:
                    row = db.execute('SELECT record_ref FROM video_delivery_events WHERE event_id=?', (event_id,)).fetchone()
                self.reply(200, store.get(row[0])) if row else self.reply(404, {'error': 'Unknown output event'})
            else:
                self.reply(404, {'error': 'Unknown management endpoint'})

        def do_POST(self) -> None:
            if self.path != '/invoke' or self.headers.get('Origin') or self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                self.reply(403, {'error': 'Use the JSON operator channel'})
                return
            try:
                value = function.invoke(parse_json(self.read_body(128 * 1024)))
                self.reply(202 if value['version'] == 'r3-function-task-status-v1' else 200, value)
            except (OSError, ValueError) as exc:
                self.reply(400, {'error': str(exc)})

    control_srv = ThreadingHTTPServer((bind_host, control_port), ControlHandler)
    control_srv.daemon_threads = True

    def _shutdown(*_args):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(json.dumps({'event': 'started', 'function': 'video_process',
                      'control': f'{bind_host}:{control_port}', 'data': f'{bind_host}:{data_port}',
                      'instance_id': instance_id, 'ffmpeg': identities['ffmpeg']['version']}), flush=True)
    try:
        control_srv.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        control_srv.server_close()
        data_srv.shutdown()
        data_srv.server_close()
        data_thread.join(timeout=3)


if __name__ == '__main__':
    main()
