"""Allow-listed, timestamped log messages. Never export raw logs or subscriber IDs."""
from datetime import datetime, timezone
import re

from .topology import Graph, event, seconds

# Protocol references describe roles, never observations.
REFERENCES = (
    ('Executor', 'Assure', '保障接口'), ('Executor', 'Gateway', '健康检查'),
    ('Assure', 'PCF', '策略授权'), ('Assure', 'SMF', '会话查询'),
    ('gNB', 'AMF', 'N2 · NGAP'), ('AMF', 'SMF', 'N11'),
    ('PCF', 'SMF', 'N7'), ('SMF', 'UPF', 'N4 · PFCP'),
    ('AMF', 'AUSF', 'N12'), ('AUSF', 'UDM', 'N13'), ('UDM', 'UDR', 'N35'),
    ('AMF', 'NRF', 'Nnrf'), ('AMF', 'NSSF', 'N22'),
)
APPLICATIONS = {'Executor': ('编排执行器', '任务执行', 'network'),
                'Assure': ('保障适配器', '原生保障', 'shield'),
                'Gateway': ('引导网关', '业务引导', 'route')}
ROLES = {'AMF': '接入管理', 'SMF': '会话管理', 'UPF': '用户面转发', 'gNB': '接入网',
         'PCF': '策略控制', 'AUSF': '认证服务', 'UDM': '用户数据', 'UDR': '数据存储',
         'NRF': '服务发现', 'NSSF': '切片选择'}
SIGNALS = {
    'AMF': (
        ('Handle Registration Request', '注册', '收到注册请求', 'gNB', 'AMF'),
        ('Send Registration Accept', '注册', '发送注册接受', 'AMF', 'gNB'),
        ('Handle Registration Complete', '注册', '收到注册完成', 'gNB', 'AMF'),
        ('Send Create SM Context Request', '会话', '请求建立会话上下文', 'AMF', 'SMF'),
    ),
    'SMF': (
        ('Receive Create SM Context Request', '会话', '收到会话上下文建立请求', 'AMF', 'SMF'),
        ('Handle PDU Session Establishment Request', '会话', '收到 PDU 会话建立请求', 'AMF', 'SMF'),
        ('Sending PFCP Session Establishment Request', '会话', 'PFCP 会话建立请求', 'SMF', 'UPF'),
        ('Received PFCP Session Establishment Response', '会话', 'PFCP 会话建立响应', 'UPF', 'SMF'),
        ('Received PFCP Session Establishment Accepted Response', '会话', 'PFCP 会话建立已接受', 'UPF', 'SMF'),
        ('Sending PFCP Session Modification Request', '会话修改', 'PFCP 会话修改请求', 'SMF', 'UPF'),
        ('Received PFCP Session Modification Response', '会话修改', 'PFCP 会话修改响应', 'UPF', 'SMF'),
        ('Sending PFCP Session Deletion Request', '会话', 'PFCP 会话删除请求', 'SMF', 'UPF'),
        ('Received PFCP Session Deletion Response', '会话', 'PFCP 会话删除响应', 'UPF', 'SMF'),
        ('In HandleSMPolicyUpdateNotify', '策略', '收到策略更新通知', 'PCF', 'SMF'),
    ),
    'PCF': (
        ('Send SM Policy Update Notification to SMF', '策略', '发送策略更新通知', 'PCF', 'SMF'),
    )
}

# Access logs and handler logs describe the same request. Only the access
# line contains its outcome. Never copy paths, addresses or identifiers.
QUERIES = {
    'PCF': ('/npcf-policyauthorization/v1/app-sessions/', '应用策略查询'),
    'SMF': ('/nsmf-oam/v1/ue-pdu-session-info/', 'PDU 会话查询'),
}
ACCESS = re.compile(r'\[GIN\]\s*\|\s*([1-5]\d\d)\s*\|[^|]*\|\s*GET\s*\|\s*([^\s|]+)\s*\|')


# The execution bridge reports operations and timestamps, never payloads.
# Each entry describes the request direction. Replies use the opposite direction.
OPERATIONS = {
    'binding': ('Executor', 'Assure', '绑定业务', '执行接口'),
    'state': ('Executor', 'Assure', '读取策略状态', '执行接口'),
    'pre-assess': ('Executor', 'Assure', '评估保障条件', '执行接口'),
    'reuse-check': ('Executor', 'Assure', '检查策略复用', '执行接口'),
    'apply': ('Executor', 'Assure', '配置保障策略', '执行接口'),
    'post-assess': ('Executor', 'Assure', '核验保障状态', '执行接口'),
    'withdraw': ('Executor', 'Assure', '撤销保障策略', '执行接口'),
    'release-binding': ('Executor', 'Assure', '解除业务绑定', '执行接口'),
    'health': ('Executor', 'Gateway', '检查引导网关', '执行接口'),
    'recheck': ('Executor', 'Gateway', '复核引导网关', '执行接口'),
    'session': ('Assure', 'SMF', '查询 PDU 会话', '接口回执'),
    'policy': ('Assure', 'PCF', '查询应用策略', '接口回执'),
    'create': ('Assure', 'PCF', '申请应用策略', '接口回执'),
    'pfcp-install': ('SMF', 'UPF', 'PFCP 安装规则', 'N4 抓包'),
    'pfcp-remove': ('SMF', 'UPF', 'PFCP 移除规则', 'N4 抓包'),
}


def exchanges(records):
    for row in records:
        phase = row.get('phase')
        if row.get('op') not in OPERATIONS or phase not in ('send', 'reply', 'error') or not seconds(row.get('at')):
            continue
        src, dst, label, origin = OPERATIONS[row['op']]
        code = row.get('status')
        direction = {'send': '请求', 'reply': '响应', 'error': '失败'}[phase]
        evidence = {'执行接口': '执行器发起调用或收到响应的时间，HTTP 状态不代表策略已生效。',
                    '接口回执': '保障适配器保存的响应记录，时间为回执记录时间。',
                    'N4 抓包': '当前策略对应的 PFCP 会话修改报文，请求和接受响应已配对。'}[origin]
        if phase == 'reply' or (phase == 'error' and code):
            src, dst = dst, src
        elif phase == 'error':
            # A timeout is local evidence, not a response from the peer.
            src, dst = '', src
        title = label + ' · ' + direction
        if code:
            title += f'（HTTP {code}）'
        item = event(row['at'], 'control', origin, title, evidence, src, dst,
                     row.get('slot', '').upper(), 'error' if phase == 'error' else 'observed',
                     key=(row['seq'], row['op'], row.get('service')))
        item.update(signalLabel=label, direction=direction, service=row.get('service', ''),
                    details={'调用序号': row['seq'], '来源': origin})
        if row.get('seenAt'):
            item['seenAt'] = row['seenAt']
        if code:
            item['details']['HTTP 状态'] = code
        yield item


def parse(role, lines, uid=''):
    for line in lines.splitlines():
        stamp, _, message = line.partition(' ')
        t = seconds(stamp)
        if t <= 0:
            continue
        message = re.sub(r'\x1b\[[0-9;]*m', '', message)
        if f'[{role}]' not in message or '[INFO]' not in message:
            continue
        if role in QUERIES and '[GIN]' in message:
            prefix, label = QUERIES[role]
            match = ACCESS.search(message)
            if not match or not match[2].startswith(prefix):
                continue
            path = match[2][len(prefix):].split('?', 1)[0]
            if not path or '/' in path:
                continue
            code = int(match[1])
            at = datetime.fromtimestamp(t, timezone.utc).isoformat(timespec='microseconds')
            result = '成功' if 200 <= code < 300 else '未找到' if code == 404 else '未成功'
            row = event(at, 'control', '查询', f'{label} · {result}（HTTP {code}）',
                        f'{role} 访问日志 · 只读查询，未确认请求方或终端',
                        target=role, kind='query' if 200 <= code < 300 else 'error', key=uid + stamp)
            yield dict(row, httpStatus=code)
            continue
        text = message.rsplit(']', 1)[-1].strip()
        for pattern, category, title, source, target in SIGNALS.get(role, ()):
            if text == pattern:
                at = datetime.fromtimestamp(t, timezone.utc).isoformat(timespec='microseconds')
                yield event(at, 'control', category, title, f'{role} 日志 · {pattern}',
                            source, target, key=uid + stamp)
                break


class LogReader:
    def __init__(self, kubeconfig):
        self.config = kubeconfig
        self.client = None
        self.seen = set()

    def collect(self, pods):
        if self.client is None:
            from kubernetes import client, config
            cfg = client.Configuration()
            config.load_kube_config(config_file=str(self.config), client_configuration=cfg, persist_config=False)
            cfg.proxy = None
            cfg.retries = 0
            self.client = client.CoreV1Api(client.ApiClient(cfg))
        issues, events = [], []
        for p in pods:
            role = p['component']
            if role not in SIGNALS or not p['ready']:
                continue
            first = p['uid'] not in self.seen
            try:
                logs = self.client.read_namespaced_pod_log(
                    p['name'], p['namespace'], container=role.lower(), timestamps=True,
                    tail_lines=1800 if first else 350, limit_bytes=450000,
                    since_seconds=86400 * 2 if first else 90, _request_timeout=(2, 4))
                events.extend(parse(role, logs, p['uid']))
                self.seen.add(p['uid'])
            except Exception:
                issues.append(f'{role} 日志暂不可用')
        return events, issues


def build(pods, *, live=False):
    graph = Graph()
    if live:
        for uid, (label, subtitle, icon) in APPLICATIONS.items():
            graph.node(uid, label, icon, subtitle=subtitle, details={'范围': '逻辑角色，实际调用以接口记录为准'})
    for role, title in ROLES.items():
        instances = [p for p in pods if p['component'] == role]
        if not instances:
            continue
        graph.node(role, role, {'gNB': 'radio', 'PCF': 'shield', 'UPF': 'route',
                                'UDR': 'database', 'AUSF': 'shield'}.get(role, 'server'),
                   subtitle=title, pod=instances[0] if len(instances) == 1 else None,
                   details={'实例数量': len(instances), '范围': '网元角色，连线按协议职责绘制'})
    for a, b, protocol in REFERENCES:
        graph.link(a, b, protocol, 'reference', '接口参考关系。实际交互以日志、调用记录或抓包为准。')
    return graph.export()
