#!/usr/bin/env python3
"""R3 流量识别（identify）容器化启动入口。

零侵入复用 services.cnf_functions.identify.identify_function 的已验证识别逻辑，
仅适配容器内 0.0.0.0 绑定与 Kubernetes Pod Downward API 元数据。
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import sys

from services.cnf_functions.common.function_instance import FunctionInstance, RecordStore, now
from services.cnf_functions.identify.identify_function import IdentifyFunction
from services.cnf_functions.identify.identify_profile import register

MAX_REQUEST_BYTES = 128 * 1024


def _pod_runtime_binding(store: RecordStore, implementation_ref: str) -> tuple[dict, str]:
    """构造 k8s_pod 运行时绑定证据，替代宿主机 /etc/machine-id 绑定。"""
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
    binding = {
        'type': 'k8s_pod',
        'pod_name': pod_info['pod_name'],
        'pod_namespace': pod_info['pod_namespace'],
        'pod_ip': pod_info['pod_ip'],
        'node_name': pod_info['node_name'],
        'worker_ref': record['ref'],
    }
    return binding, record['ref']


def _ensure_initialized(state_dir: Path, instance_id: str) -> tuple[RecordStore, dict, dict]:
    """幂等初始化容器状态目录与不可变 profile 注册。"""
    state_dir.mkdir(parents=True, exist_ok=True)
    store = RecordStore(state_dir)
    profile = register(store)
    desc_path = state_dir / 'instance.json'
    if not desc_path.exists():
        descriptor = {
            'version': 'r3-identify-instance-config-v1',
            'instance_id': instance_id,
            'function_id': 'traffic-identification',
            'profile_ref': profile['ref'],
        }
        desc_path.write_text(json.dumps(descriptor, indent=2), encoding='utf-8')
    else:
        descriptor = json.loads(desc_path.read_text(encoding='utf-8'))
    return store, descriptor, profile


def main() -> None:
    state_dir = Path(os.environ.get('R3_STATE_DIR', '/var/lib/r3-identify'))
    instance_id = os.environ.get('R3_INSTANCE_ID') or os.environ.get('POD_NAME') or 'r3-identify-pod-01'
    bind_host = os.environ.get('R3_BIND_HOST', '0.0.0.0')
    control_port = int(os.environ.get('R3_CONTROL_PORT', '8775'))

    store, descriptor, profile = _ensure_initialized(state_dir, instance_id)
    instance = FunctionInstance(store, profile['implementation_ref'], 'identify', IdentifyFunction())
    runtime_binding, worker_ref = _pod_runtime_binding(store, profile['implementation_ref'])

    def health_payload() -> dict:
        return {
            'instance_id': descriptor['instance_id'],
            'function_id': 'traffic-identification',
            'implementation_ref': profile['implementation_ref'],
            'configuration_ref': profile['configuration_ref'],
            'runtime_bindings': [runtime_binding],
            'node_bindings': [{'name': runtime_binding['node_name']}] if runtime_binding['node_name'] != 'unknown' else None,
            'state': 'ready',
            'observed_at': now(),
            'evidence_refs': [worker_ref],
        }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self, code: int, value: dict) -> None:
            body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == '/healthz':
                self._reply(200, health_payload())
            elif self.path == '/profile':
                self._reply(200, profile)
            else:
                self._reply(404, {'error': 'Unknown instance resource'})

        def do_POST(self) -> None:
            self.connection.settimeout(15)
            if self.path != '/invoke':
                self._reply(404, {'error': 'Unknown function endpoint'})
                return
            if self.headers.get('Origin') or self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                self._reply(403, {'error': 'Only the JSON operator channel is accepted'})
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= MAX_REQUEST_BYTES or self.headers.get('Transfer-Encoding'):
                    raise ValueError('Invalid request framing or size')
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError('Incomplete request')
                request = json.loads(raw.decode('utf-8'))
                self._reply(200, instance.invoke(request))
            except (OSError, ValueError) as exc:
                self._reply(400, {'error': str(exc)})

    server = ThreadingHTTPServer((bind_host, control_port), Handler)
    server.daemon_threads = True

    def _shutdown(*_args):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(json.dumps({'event': 'started', 'function': 'identify', 'bind': f'{bind_host}:{control_port}',
                      'instance_id': instance_id}), flush=True)
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
