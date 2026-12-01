#!/usr/bin/env python3
"""R3 业务引导（steer）容器化启动入口。

零侵入复用 services.cnf_functions.steer.http_steering / steer_function 的核心引擎，
适配容器内 0.0.0.0 双端口监听与 Kubernetes Pod 元数据。
"""

from __future__ import annotations

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import threading
from urllib.parse import parse_qs, urlsplit

from services.cnf_functions.common.function_host import private_record
from services.cnf_functions.common.function_instance import RecordStore, now
from services.cnf_functions.common.function_json import parse_json
from services.cnf_functions.common.function_mutations import MutatingFunctionInstance
from services.cnf_functions.steer.http_steering import SteeringEngine, data_server
from services.cnf_functions.steer.steer_function import SteerFunction
from services.cnf_functions.steer.steer_profile import register


def _pod_runtime(store: RecordStore, implementation_ref: str) -> dict:
    """构造 k8s_pod 运行时绑定记录。"""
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
    return {
        'type': 'k8s_pod',
        'pod_name': pod_info['pod_name'],
        'pod_namespace': pod_info['pod_namespace'],
        'pod_ip': pod_info['pod_ip'],
        'node_name': pod_info['node_name'],
        'worker_ref': record['ref'],
    }


def main() -> None:
    spec = json.loads(Path('/app/config.json').read_text(encoding='utf-8'))
    settings = dict(spec['settings'])
    state_dir = Path(os.environ.get('R3_STATE_DIR', '/var/lib/r3-steer'))
    state_dir.mkdir(parents=True, exist_ok=True)
    instance_id = os.environ.get('R3_INSTANCE_ID') or os.environ.get('POD_NAME') or spec['default_instance_id']
    bind_host = os.environ.get('R3_BIND_HOST', '0.0.0.0')
    control_port = int(os.environ.get('R3_CONTROL_PORT', str(settings['control_port'])))
    data_port = int(os.environ.get('R3_DATA_PORT', str(settings['data_port'])))
    advertised_ip = os.environ.get('POD_IP', '127.0.0.1')

    store = RecordStore(state_dir)
    profiles = register(store, settings['max_body_bytes'])
    implementation = next(iter(profiles.values()))['implementation_ref']
    runtime = _pod_runtime(store, implementation)
    generation = runtime['worker_ref']

    backend = private_record(store, 'r3-http-steering-backend-v1', {
        'runtime_bindings': [runtime],
        'implementation_ref': implementation,
        'generation_ref': generation,
        'observed_at': now(),
        'data_address': advertised_ip,
        'data_port': data_port,
    })
    engine = SteeringEngine(
        store,
        generation,
        settings['allowed_networks'],
        settings['allowed_ports'],
        max_body_bytes=settings['max_body_bytes'],
    )
    instance = MutatingFunctionInstance(store, implementation, 'steer', SteerFunction(engine, backend['ref']))

    # 数据面 HTTP 监听（接收业务 HTTP/1 POST 并转发到目标核心/边缘端点）
    data_srv = data_server(engine, bind_host, data_port)
    data_thread = threading.Thread(target=data_srv.serve_forever, daemon=True)
    data_thread.start()

    def health_payload() -> dict:
        evidence = private_record(store, 'r3-http-steering-readiness-v1', {
            'generation_ref': generation,
            'data_thread_alive': data_thread.is_alive(),
            'observed_at': now(),
        })
        return {
            'instance': {
                'instance_id': instance_id,
                'function_id': 'business-steering',
                'implementation_ref': implementation,
                'configuration_ref': None,
                'runtime_bindings': [runtime],
                'node_bindings': [{'name': runtime['node_name']}] if runtime['node_name'] != 'unknown' else None,
                'state': 'ready' if data_thread.is_alive() else 'not_ready',
                'observed_at': evidence['content']['observed_at'],
                'evidence_refs': [evidence['ref']],
            },
            'backend_ref': backend['ref'],
            'generation_ref': generation,
            'profiles': profiles,
            'data_address': advertised_ip,
            'data_port': data_port,
        }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self, code: int, value: dict) -> None:
            body = json.dumps(value, allow_nan=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            if parsed.path == '/healthz':
                self._reply(200, health_payload())
            elif parsed.path == '/route':
                values = parse_qs(parsed.query)
                if set(values) != {'binding_ref'} or len(values['binding_ref']) != 1:
                    self._reply(400, {'error': 'One binding reference is required'})
                    return
                route = engine.current(values['binding_ref'][0])
                self._reply(200, {'route': route, 'generation_ref': generation, 'observed_at': now()})
            elif parsed.path.startswith('/events/'):
                event_id = parsed.path.split('/')[-1]
                with closing(store.connect()) as db:
                    row = db.execute('SELECT event_ref FROM steering_events WHERE event_id=?', (event_id,)).fetchone()
                self._reply(200, store.get(row[0])) if row else self._reply(404, {'error': 'No recorded event'})
            else:
                self._reply(404, {'error': 'Unknown instance endpoint'})

        def do_POST(self) -> None:
            self.connection.settimeout(15)
            if self.path != '/invoke' or self.headers.get('Origin') or self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                self._reply(403, {'error': 'Use the JSON operator channel'})
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 128 * 1024 or self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
                    raise ValueError('Invalid request framing or size')
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError('Incomplete request')
                request = parse_json(raw)
                if not data_thread.is_alive():
                    raise ValueError('Data-plane listener is unavailable')
                value = instance.invoke(request)
                self._reply(202 if value['version'] == 'r3-function-task-status-v1' else 200, value)
            except (ValueError, OSError) as exc:
                self._reply(400, {'error': str(exc)})

    control_srv = ThreadingHTTPServer((bind_host, control_port), Handler)
    control_srv.daemon_threads = True

    def _shutdown(*_args):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(json.dumps({'event': 'started', 'function': 'steer',
                      'control': f'{bind_host}:{control_port}', 'data': f'{bind_host}:{data_port}',
                      'instance_id': instance_id}), flush=True)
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
