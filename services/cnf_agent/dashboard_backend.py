"""Local kubectl-ai process and bounded Web API adapter for the dashboard."""
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
BINARY = ROOT / 'services/cluster_dashboard/bin/kubectl-ai.exe'
CONFIG = ROOT / '.work/cluster-dashboard/agent.local.json'
PROMPT = Path(__file__).parent / 'prompts/dashboard.txt'
SESSION_ID = r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}'
TERMINAL = {'idle', 'done'}


class Backend:
    def __init__(self, enabled=True):
        self.enabled = enabled
        self.token = secrets.token_hex(24)
        self.instance = secrets.token_hex(16)
        self.lock = threading.RLock()
        self.process = None
        self.base = None
        self.requests = {}
        self.pending_messages = {}
        self.resolved_choices = set()
        self.running_model = None

    def settings(self):
        value = json.loads(CONFIG.read_text(encoding='utf-8-sig')) if CONFIG.exists() else {}
        return {
            'api_key': os.environ.get('OPENAI_API_KEY') or value.get('api_key', ''),
            'endpoint': os.environ.get('OPENAI_ENDPOINT') or value.get('endpoint', 'https://api.deepseek.com/v1'),
            'model': value.get('model', 'deepseek-chat'),
            'kubeconfig': value.get('kubeconfig', str(Path.home() / '.kube/kubectl-ai-free5gc.yaml')),
        }

    def state(self):
        with self.lock:
            try:
                settings = self.settings()
                configured = bool(settings['api_key'] and Path(settings['kubeconfig']).is_file())
                model = settings['model']
            except (OSError, ValueError, TypeError):
                configured, model = False, 'deepseek-chat'
            running = self.process is not None and self.process.poll() is None
            return {'enabled': self.enabled, 'configured': configured, 'running': running,
                    'model': self.running_model if running else model,
                    'cluster': 'free5gc-3node', 'token': self.token,
                    'instance': self.instance,
                    'sessionStorage': 'memory', 'binaryAvailable': BINARY.is_file()}

    def start(self):
        with self.lock:
            if not self.enabled:
                raise RuntimeError('归档回放模式不连接真实智能体。')
            if self.process is not None and self.process.poll() is None:
                return self.state()
            settings = self.settings()
            if not settings['api_key']:
                raise RuntimeError('请在本机私有配置或 OPENAI_API_KEY 中配置模型密钥。')
            if not BINARY.is_file() or not shutil.which('kubectl'):
                raise RuntimeError('请确认 Dashboard 内的 kubectl-ai.exe 和本机 kubectl 可用。')
            config = Path(settings['kubeconfig']).resolve(strict=True)
            flags = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
            # Refuse a cloud/default cluster even if its credentials happen to work.
            command = ['kubectl', '--kubeconfig', str(config), '--request-timeout=8s']
            context = subprocess.run(command + ['config', 'current-context'], capture_output=True,
                                     text=True, timeout=12, **flags)
            if context.returncode or context.stdout.strip() != 'free5gc-3node':
                raise RuntimeError('集群配置的当前上下文必须为 free5gc-3node。')
            nodes = subprocess.run(command + ['get', 'nodes', '-o', 'json'], capture_output=True,
                                   text=True, encoding='utf-8', timeout=12, **flags)
            if nodes.returncode:
                raise RuntimeError('实验集群不可达，请检查三台 VM 和本机 16443 SSH 转发。')
            names = {item['metadata']['name'] for item in json.loads(nodes.stdout)['items']}
            if names != {'lhm-virtual-machine', 'worker-upf', 'ran-test'}:
                raise RuntimeError('节点身份与本项目三节点集群不符，已停止连接。')
            directory = ROOT / '.work/cluster-dashboard/agent'
            directory.mkdir(parents=True, exist_ok=True)
            tools = directory / 'empty-tools.yaml'
            tools.write_text('tools: []\n', encoding='utf-8')
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', 0))
                port = probe.getsockname()[1]
            self.base = f'http://127.0.0.1:{port}'
            env = dict(os.environ, OPENAI_API_KEY=settings['api_key'], OPENAI_ENDPOINT=settings['endpoint'],
                       KUBECONFIG=str(config))
            env.pop('OPENAI_USE_RESPONSES_API', None)
            command = [str(BINARY), '--llm-provider=openai', '--model', settings['model'],
                       '--kubeconfig', str(config), '--ui-type=web', '--ui-listen-address', f'127.0.0.1:{port}',
                       '--trace-path', os.devnull, '--max-iterations=12', '--skip-permissions=false',
                       '--session-backend=memory', '--custom-tools-config', str(tools),
                       '--extra-prompt-paths', str(PROMPT)]
            with (directory / 'stdout.log').open('ab') as stdout, (directory / 'stderr.log').open('ab') as stderr:
                self.process = subprocess.Popen(command, cwd=directory, env=env, stdin=subprocess.DEVNULL,
                                                stdout=stdout, stderr=stderr, **flags)
            self.instance = secrets.token_hex(16)
            self.running_model = settings['model']
            self.requests.clear()
            self.pending_messages.clear()
            self.resolved_choices.clear()
            metadata = {'pid': self.process.pid, 'binary': str(BINARY), 'url': self.base,
                        'instance': self.instance, 'command': command}
            (directory / 'process.json').write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
            for _ in range(40):
                if self.process.poll() is not None:
                    break
                try:
                    self.request('/api/sessions')
                    return self.state()
                except OSError:
                    time.sleep(.2)
            self.close()
            raise RuntimeError('智能体启动失败，请查看本机 .work/cluster-dashboard/agent 日志。')

    def close(self):
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)

    def require_running(self, instance=None):
        if self.process is None or self.process.poll() is not None:
            raise RuntimeError('智能体尚未连接或进程已退出，请重新连接。')
        if instance is not None and instance != self.instance:
            raise RuntimeError('智能体实例已变化，请刷新会话后再操作。')

    def request(self, path, form=None, method=None):
        data = urlencode(form).encode() if form is not None else None
        req = Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header('Content-Type', 'application/x-www-form-urlencoded')
        with urlopen(req, timeout=15) as response:
            body = response.read(4 * 1024 * 1024)
            return json.loads(body) if body else {}

    def sessions(self):
        self.require_running()
        # Upstream includes internal stores in its session objects. Return metadata only.
        return [{'id': item['ID'], 'name': item.get('Name', ''), 'state': item.get('AgentState', 'idle'),
                 'createdAt': item.get('CreatedAt')} for item in (self.request('/api/sessions') or [])]

    def open_stream(self, session, instance):
        self.require_running(instance)
        if not re.fullmatch(SESSION_ID, session) or session not in {s['id'] for s in self.sessions()}:
            raise ValueError('会话不存在，请新建或重新选择会话。')
        return urlopen(self.base + f'/api/sessions/{session}/stream', timeout=20)

    def snapshot(self, session):
        with self.open_stream(session, self.instance) as response:
            for _ in range(10):
                line = response.readline(4 * 1024 * 1024)
                if line.startswith(b'data: '):
                    return json.loads(line[6:])
        raise RuntimeError('尚未取得会话状态，请等待同步后操作。')

    def mutate(self, action, value):
        if not isinstance(value, dict):
            raise ValueError('请求必须为 JSON 对象。')
        required = {'instance', 'requestId'}
        fields = {'create': set(), 'send': {'session', 'text'},
                  'choose': {'session', 'choice', 'messageId'}, 'rename': {'session', 'name'},
                  'delete': {'session'}}
        if action not in fields or set(value) != required | fields[action]:
            raise ValueError('请求字段不符合接口要求。')
        request_id = value['requestId']
        if not isinstance(request_id, str) or not re.fullmatch(r'[a-f0-9-]{32,40}', request_id):
            raise ValueError('请求编号不合法。')
        fingerprint = json.dumps([action, value], sort_keys=True, ensure_ascii=False)
        with self.lock:
            self.require_running(value['instance'])
            if request_id in self.requests:
                saved = self.requests[request_id]
                if saved['fingerprint'] != fingerprint:
                    raise ValueError('同一请求编号不能用于不同内容。')
                if 'result' in saved:
                    return saved['result']
                raise RuntimeError('该请求结果尚未确认，请同步原会话，勿重复发送。')
            if len(self.requests) >= 10000:
                raise RuntimeError('本进程请求记录已满，请在任务结束后重启服务。')
            if action == 'create':
                path, form, method = '/api/sessions', {}, 'POST'
            else:
                session = value['session']
                if not isinstance(session, str) or not re.fullmatch(SESSION_ID, session):
                    raise ValueError('会话编号不合法。')
                snapshot = self.snapshot(session)
                state = snapshot['agentState']
                messages = snapshot.get('messages') or []
                message_ids = {m['ID'] for m in messages}
                previous = self.pending_messages.get(session)
                if previous is not None and action in ('send', 'delete'):
                    completed = any(m['ID'] not in previous and
                                    (m['Type'] == 'error' or (m['Source'] == 'model' and m['Type'] == 'text'))
                                    for m in messages)
                    if completed and state in TERMINAL:
                        del self.pending_messages[session]
                    else:
                        raise RuntimeError('上一条消息仍待同步，请核对原会话，勿重复发送。')
                path, method = f'/api/sessions/{session}', 'POST'
                if action == 'send':
                    text = value['text']
                    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 8000:
                        raise ValueError('消息长度必须为 1–8000 字。')
                    if state not in TERMINAL:
                        raise RuntimeError('当前会话正在处理或等待确认，请先完成当前步骤。')
                    path, form = path + '/send-message', {'q': text.strip()}
                elif action == 'choose':
                    choices = [m for m in snapshot.get('messages') or [] if m['Type'] == 'user-choice-request']
                    if state != 'waiting-for-input' or not choices or choices[-1]['ID'] != value['messageId']:
                        raise RuntimeError('该确认已过期，请同步当前会话。')
                    if type(value['choice']) is not int or value['choice'] not in (1, 3):
                        raise ValueError('仅支持同意本次或拒绝本次操作。')
                    if (session, value['messageId']) in self.resolved_choices:
                        raise RuntimeError('该确认已转发，请同步原会话，勿重复确认。')
                    path, form = path + '/choose-option', {'choice': value['choice']}
                elif action == 'rename':
                    name = value['name']
                    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
                        raise ValueError('会话名称长度必须为 1–80 字。')
                    path, form = path + '/rename', {'name': name.strip()}
                else:
                    if state not in TERMINAL:
                        raise RuntimeError('请在当前会话结束后删除。')
                    form, method = None, 'DELETE'
            # Claim before forwarding. An uncertain response must never replay a tool-triggering request.
            saved = {'fingerprint': fingerprint}
            self.requests[request_id] = saved
            if action == 'send':
                self.pending_messages[session] = message_ids
            elif action == 'choose':
                self.resolved_choices.add((session, value['messageId']))
            try:
                saved['result'] = self.request(path, form, method)
            except (OSError, ValueError, HTTPError) as exc:
                raise RuntimeError('请求已转发但结果未确认，请同步原会话后核对。') from exc
            return saved['result']
