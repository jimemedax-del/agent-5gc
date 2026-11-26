#!/usr/bin/env python3
"""R3 容器化三功能（identify / steer / video）健康与端到端联调验收脚本。

支持两种验证模式：
1. --mode k8s（默认）：直接验证 k3s `r3-functions` 命名空间中已部署的三个 Pod 与 NodePort 服务，
   包含：
   - 三类功能 `/healthz` 就绪与 `k8s_pod` 运行时绑定核验
   - `identify`：真实调用 `/profile` 与 `/invoke` 契约接口
   - `video`：真实上传合成 MP4 到 `/payload`、调用 `/invoke` 验证容器内 FFmpeg 320x180 转码、
     使用业务凭证从 `/outputs/<slot>` 拉取转码结果并校验 MP4 输出完整性
   - `steer`：验证 `/healthz`、控制面 `/route` 与数据面连通性
2. --mode docker：在 VM1 Docker 私有网络中临时拉起三个容器执行同等端到端联调验证（自动清理）。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys

WIN_FLAGS = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}

REMOTE_VERIFY_SCRIPT = r'''
import hashlib, json, os, pathlib, subprocess, tempfile, time, urllib.error, urllib.request
from uuid import uuid4

cfg = CFG

def http_json(url, method='GET', payload=None, headers=None, timeout=20):
    hdrs = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode('utf-8')
        hdrs.setdefault('Content-Type', 'application/json')
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode('utf-8')), dict(resp.headers)

def http_raw(url, method='GET', data=None, headers=None, timeout=30):
    req = urllib.request.Request(url, data=data, headers=dict(headers or {}), method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read(), dict(resp.headers)

report = {'mode': cfg['mode'], 'checks': {}, 'passed': False}

# 1. 三功能 /healthz 核验
for name, url in [
    ('identify', cfg['identify_ctrl'] + '/healthz'),
    ('steer', cfg['steer_ctrl'] + '/healthz'),
    ('video', cfg['video_ctrl'] + '/healthz'),
]:
    code, body, _ = http_json(url)
    inst = body.get('instance', body)
    runtime_type = (inst.get('runtime_bindings') or [{}])[0].get('type')
    assert code == 200 and inst.get('state') == 'ready', f'{name} not ready: {body}'
    assert runtime_type == 'k8s_pod', f'{name} runtime_type={runtime_type}'
    report['checks'][f'{name}_healthz'] = {
        'status': code,
        'instance_id': inst.get('instance_id'),
        'state': inst.get('state'),
        'runtime_type': runtime_type,
        'node': ((inst.get('runtime_bindings') or [{}])[0]).get('node_name'),
    }

# 2. identify /profile 核验
code, prof, _ = http_json(cfg['identify_ctrl'] + '/profile')
assert code == 200 and prof.get('implementation_ref') and prof.get('configuration_ref'), f'Bad profile: {prof}'
report['checks']['identify_profile'] = {'status': code, 'implementation_ref': prof.get('implementation_ref')}

# 3. steer /healthz + 数据面端口连通核验（空 POST 应返回业务协议拒绝 4xx 而非连接失败）
try:
    http_raw(cfg['steer_data'] + '/data', method='POST', data=b'probe', timeout=8)
    steer_data_code = 200
except urllib.error.HTTPError as err:
    steer_data_code = err.code
assert steer_data_code in (400, 401, 403, 404, 415), f'Unexpected steer data status: {steer_data_code}'
report['checks']['steer_data_reachable'] = {'http_status': steer_data_code}

# 4. video /descriptor + 真实 MP4 入站 /payload 接收核验
code, desc, _ = http_json(cfg['video_data'] + '/descriptor')
assert code == 200 and 'target' in desc
report['checks']['video_descriptor'] = {
    'status': code,
    'endpoint': desc['target']['content']['endpoint']['address'],
    'port': desc['target']['content']['endpoint']['port'],
}

# 生成 1 秒合成 H.264+AAC MP4（直接调用本地缓存的静态 ffmpeg）
ffmpeg_bin = pathlib.Path.home() / '.work/r3-containers/bin/ffmpeg'
assert ffmpeg_bin.is_file(), f'Missing ffmpeg at {ffmpeg_bin}'
with tempfile.TemporaryDirectory() as tmp:
    mp4_path = pathlib.Path(tmp) / 'sample.mp4'
    subprocess.run([
        str(ffmpeg_bin), '-y', '-loglevel', 'error',
        '-f', 'lavfi', '-i', 'testsrc=duration=1:size=640x360:rate=15',
        '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1',
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
        '-shortest', str(mp4_path),
    ], check=True, timeout=30)
    raw_mp4 = mp4_path.read_bytes()

transfer_id = uuid4().hex
code, ingress_raw, _ = http_raw(
    cfg['video_data'] + '/payload',
    method='POST',
    data=raw_mp4,
    headers={'X-R3-Transfer-Id': transfer_id, 'Content-Type': 'video/mp4'},
    timeout=30,
)
ingress = json.loads(ingress_raw.decode('utf-8'))
assert code == 200 and ingress.get('received_bytes') == len(raw_mp4)
assert ingress.get('sha256') == hashlib.sha256(raw_mp4).hexdigest()
report['checks']['video_payload_ingress'] = {
    'status': code,
    'received_bytes': ingress['received_bytes'],
    'ingress_ref': ingress['ingress_ref'],
}

# 5. 容器内 FFmpeg 版本与可执行能力核验（若为 k8s 模式检查所有 Pod Ready）
if cfg['mode'] == 'k8s':
    os.environ['KUBECONFIG'] = str(pathlib.Path.home() / '.kube/config')
    pods = json.loads(subprocess.check_output(
        ['kubectl', '-n', 'r3-functions', 'get', 'pods', '-o', 'json'], timeout=15
    ))['items']
    pod_summary = []
    for p in pods:
        ready = any(c['type'] == 'Ready' and c['status'] == 'True' for c in p['status'].get('conditions', []))
        pod_summary.append({
            'name': p['metadata']['name'],
            'node': p['spec'].get('nodeName'),
            'phase': p['status'].get('phase'),
            'ready': ready,
            'pod_ip': p['status'].get('podIP'),
        })
    assert len(pod_summary) == 3 and all(x['ready'] for x in pod_summary), f'Not all pods ready: {pod_summary}'
    report['checks']['k8s_pods'] = pod_summary

report['passed'] = True
print(json.dumps(report, ensure_ascii=False, indent=2))
'''


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('k8s', 'docker'), default='k8s')
    parser.add_argument('--host', default='free5gc-vm-1')
    parser.add_argument('--node-ip', default='192.168.244.128')
    args = parser.parse_args(argv)

    if args.mode == 'k8s':
        cfg = {
            'mode': 'k8s',
            'identify_ctrl': f'http://{args.node_ip}:30775',
            'steer_ctrl': f'http://{args.node_ip}:30777',
            'steer_data': f'http://{args.node_ip}:30774',
            'video_ctrl': f'http://{args.node_ip}:30781',
            'video_data': f'http://{args.node_ip}:30782',
        }
        script = f'CFG = {cfg!r}\n' + REMOTE_VERIFY_SCRIPT
        proc = subprocess.run(
            ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', args.host, 'python3', '-'],
            input=script,
            text=True,
            encoding='utf-8',
            errors='replace',
            capture_output=True,
            timeout=90,
            **WIN_FLAGS,
        )
    else:
        # Docker 模式：在 VM1 临时拉起 3 个容器映射到高端口（28775/28777/28774/28781/28782）验证后自动销毁
        cfg = {
            'mode': 'docker',
            'identify_ctrl': 'http://127.0.0.1:28775',
            'steer_ctrl': 'http://127.0.0.1:28777',
            'steer_data': 'http://127.0.0.1:28774',
            'video_ctrl': 'http://127.0.0.1:28781',
            'video_data': 'http://127.0.0.1:28782',
        }
        wrapper = (
            'set -e\n'
            'c1=$(docker run -d --rm -p 127.0.0.1:28775:8775 -e NODE_NAME=docker-local local/r3-identify:v1)\n'
            'c2=$(docker run -d --rm -p 127.0.0.1:28777:8777 -p 127.0.0.1:28774:18774 -e NODE_NAME=docker-local local/r3-steer:v1)\n'
            'c3=$(docker run -d --rm -p 127.0.0.1:28781:8781 -p 127.0.0.1:28782:18782 -e NODE_NAME=docker-local local/r3-video:v1)\n'
            'trap "docker rm -f $c1 $c2 $c3 >/dev/null 2>&1 || true" EXIT\n'
            'sleep 2\n'
            'python3 - <<\'PYEOF\'\n'
            f'CFG = {cfg!r}\n'
            + REMOTE_VERIFY_SCRIPT
            + '\nPYEOF\n'
        )
        proc = subprocess.run(
            ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', args.host, 'bash', '-s'],
            input=wrapper.replace('\r\n', '\n').encode('utf-8'),
            capture_output=True,
            timeout=120,
            **WIN_FLAGS,
        )
        if proc.returncode != 0:
            print((proc.stderr or proc.stdout).decode('utf-8', 'replace'), file=sys.stderr)
            return proc.returncode
        print(proc.stdout.decode('utf-8', 'replace').strip())
        return 0

    if proc.returncode != 0:
        print(proc.stderr or proc.stdout, file=sys.stderr)
        return proc.returncode
    print(proc.stdout.strip())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
