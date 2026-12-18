"""Adapters for endpoint telemetry, explicit service routes and bounded HTTP evidence."""
import json
import re
import subprocess
import sys
import time

from .topology import Graph, event, now, number, seconds


class TunnelReader:
    """Short interval deltas for registered UE tunnels during active experiments."""
    def __init__(self, config):
        self.config = str(config)
        self.previous = {}

    def sample(self, pods, mapping):
        samples = {}
        for pod in pods:
            slot = slot_for(pod['name'], mapping)
            stat = next(iter(pod.get('interfaceTraffic') or []), {})
            if not slot or not pod['ready'] or not stat.get('uid'):
                continue
            try:
                proc = subprocess.run(
                    ['kubectl', '--kubeconfig', self.config, '--request-timeout=3s', '-n', pod['namespace'],
                     'exec', pod['name'], '-c', pod['containers'][0]['name'], '--', 'ip', '-s', '-j', 'link', 'show'],
                    capture_output=True, timeout=4, check=True,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0)
                link = next(x for x in json.loads(proc.stdout) if x['ifname'] == stat['name']
                            and x['ifindex'] == stat['index'])
                counts = link.get('stats64') or link['stats']
                current = (stat['uid'], time.monotonic(), counts['rx']['bytes'], counts['tx']['bytes'])
                old = self.previous.get(slot)
                self.previous[slot] = current
                if old and old[0] == current[0] and 0.35 < current[1] - old[1] < 8:
                    rates = [(current[i] - old[i]) * 8e-6 / (current[1] - old[1]) for i in (2, 3)]
                    if all(number(r) for r in rates):
                        samples[slot] = (pod['id'], now(), *rates)
            except (OSError, KeyError, StopIteration, ValueError, subprocess.SubprocessError):
                self.previous.pop(slot, None)
        return samples


def traffic_events(graph, samples):
    events = []
    for slot, (pod, at, down, up) in samples.items():
        node = graph.nodes.get(slot)
        if not node or node['pod'] != pod or time.time() - seconds(at) > 7:
            continue
        node['details'].update({'隧道下行': f'{down:.3f} Mbps', '隧道上行': f'{up:.3f} Mbps', '采样时间': at})
        for e in graph.edges:
            if e['source'] == slot:
                e.update(forward=up > 0, reverse=down > 0, at=at,
                         kind='correlated' if down + up else 'reference')
                e['details']['活动状态'] = '终端隧道活动' if down + up else '空闲'
                if down + up:
                    events.append(event(at, 'user', '隧道', f'{slot} · ↑ {up:.3f}  ↓ {down:.3f} Mbps',
                                        '终端隧道总量，非逐流速率', slot=slot, kind='correlated'))
    return events


def read(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4_000_000:
        return {}
    value = json.loads(path.read_text(encoding='utf-8-sig'))
    return value if isinstance(value, dict) else {}


def slot_for(name, mapping):
    return next((key.upper() for key, v in mapping.items()
                 if name == v[0] or name.startswith(v[0] + '-')), '')


def base(data, mapping, resident):
    g = Graph()
    names = {}
    for pod in sorted(data['pods'], key=lambda p: p['component']):
        role = pod['component']
        slot = slot_for(pod['name'], mapping)
        if not slot and re.fullmatch(r'UE\d+', role):
            slot = role
        if not slot and role not in ('UPF', 'gNB'):
            continue
        uid = slot or role
        if uid in g.nodes:
            uid = pod['id']
        names[pod['id']] = uid
        traffic = next(iter(pod.get('interfaceTraffic') or []), {})
        details = {}
        if slot:
            for key, label in (('rxMbps', '隧道下行'), ('txMbps', '隧道上行')):
                if number(traffic.get(key)):
                    details[label] = f"{traffic[key]:.3f} Mbps"
            details['统计范围'] = '终端隧道全部流量，含协议开销'
            details['采样时间'] = traffic.get('at')
        subtitle = ' · '.join(traffic.get('addresses') or []) if slot else (
            '用户面转发' if role == 'UPF' else '无线接入')
        g.node(uid, slot or role, 'phone' if slot else 'radio' if role == 'gNB' else 'route',
               pod=pod, slot=slot, subtitle=subtitle or '隧道未知', details=details)
    for link in data.get('trafficLinks', []):
        a, b = names.get(link['source']), names.get(link['target'])
        if not a or not b:
            continue
        active = link['status'] == 'active'
        g.link(a, b, 'N3 · GTP-U' if link['segment'] == 'n3' else '接入',
               'correlated' if active else 'reference', link['evidence'],
               slot=g.nodes[a]['slot'], forward=active and link['forwardActive'],
               reverse=active and link['reverseActive'], at=data['observedAt'],
               details={'观测范围': link['scope'], '活动状态': {
                   'active': '同向活动', 'idle': '空闲', 'unmatched': '活动不匹配'
               }.get(link['status'], '未知')})
    g.node('DN', 'DN', 'cloud', subtitle='数据网络')
    g.link('UPF', 'DN', 'N6', 'reference', '用户面出口参考关系，未据此推断流量命中。')
    if 'UPF' in g.nodes:
        details = g.nodes['UPF']['details']
        if resident.get('updatedAt'):
            details.update({'编排记录时间': resident['updatedAt'],
                            '已分配 / 预算': f"{resident['committedMbps']} / {resident['limitMbps']} Mbps"})
        for policy in resident.get('policies', []):
            slot = policy['slot'].upper()
            details[slot] = f"队列 {policy.get('class_id')} · 分配 {policy.get('committed_mbps')} Mbps"
    return g


def _legacy_chains(stages, names):
    """Compatibility for old sessions without a machine-readable plan."""
    by_name = {label: fid for fid, label in names.items()}
    for group in stages.get('decision', {}).get('details', []):
        if group.get('group') != '业务链方案':
            continue
        for line in group['items']:
            who, mark, chain = line.partition('：')
            if not mark or not who.split():
                continue
            yield dict(slot=who.split()[0], service='', label=who.partition(' ')[2],
                       steps=[dict(functionId=by_name.get(n,n)) for n in chain.split('（')[0].split(' → ')])


def plan(graph, job, names, functions, *, draw, observed_at):
    """A step occurrence belongs to one chain, even for a shared runtime instance."""
    rows = []
    stages = {s['id']: s for s in job.get('stages', [])}
    if stages.get('validate', {}).get('status') != 'done' or 'UPF' not in graph.nodes:
        return rows
    chains = job['serviceChains'] if 'serviceChains' in job else _legacy_chains(stages, names)
    for chain in chains:
        slot, service = (chain['slot'] or '').upper(), chain['service']
        if slot not in graph.nodes:
            continue
        hops = [dict(id='UPF', label='UPF')]
        for step in chain['steps']:
            fid = step['functionId']
            spec = functions.get(fid, {})
            if spec.get('plane') == 'control' or spec.get('kind') in ('assure', 'identify'):
                continue
            key = f"{job['id']}/{slot}/{service}/{len(hops)}" if service else f'{slot}/{fid}'
            hops.append(dict(id=key, label=names.get(fid, fid), functionId=fid, node=step.get('node'),
                             serviceLabel=chain['label'], subtitle='已规划',
                             details={'功能标识':fid, '规划节点':step.get('node') or '未指定'}))
        if len(hops) < 2:
            continue
        evidence = '已校验方案中的逻辑顺序，时间为首次读取方案的时间，未证明已转发。'
        path = ' → '.join(h['label'] for h in hops)
        row = event(observed_at, 'user', '规划', f'{slot} · {path}', evidence,
                    slot=slot, kind='planned', key=service)
        if service:
            row['service'] = service
        rows.append(row)
        if draw:
            graph.path(hops, 'planned', evidence, slot=slot, label='规划', service=service, at=observed_at)
    return rows


def withdraw_plan(graph, slot, service):
    graph.edges = [e for e in graph.edges if not (e['slot'] == slot and e['kind'] == 'planned'
                   and e.get('jobId') == graph.job_id and e.get('service','') == service)]
    connected = {e[k] for e in graph.edges for k in ('source', 'target')}
    graph.nodes = {k: n for k, n in graph.nodes.items()
                   if n['slot'] != slot or k == slot or k in connected}


def route_evidence(folder, mapping, functions, names):
    """Read only the allow-listed receipt fields. Route identity must agree across files."""
    prep = read(folder / 'prepared.json')
    route = prep.get('route', {})
    basis = prep.get('basis', {})
    ue = basis.get('ue_runtime_binding', {})
    slot = slot_for(ue.get('name', ''), mapping)
    targets = route.get('instance_ids') or []
    binding, service = prep.get('binding_ref'), basis.get('service_id')
    if (not slot or not binding or not service or not ue.get('uid') or route.get('state') != 'installed'
            or route.get('service_ids') != [service] or not route.get('ref') or len(targets) != 1
            or seconds(route.get('observed_at')) <= 0):
        return [], []
    fid = next((k for k, v in functions.items() if v.get('instance_id') == targets[0]), targets[0])
    gateway = next((k for k, v in functions.items() if v.get('kind') == 'steer'), 'gateway')
    a, b = f'{slot}/{gateway}', f'{slot}/{fid}'
    title = names.get(fid, fid)
    events = [event(route['observed_at'], 'user', '引导', f'{slot} · 已安装临时引导规则',
                    '引导网关配置回执', a, b, slot, 'configured')]
    up = read(folder / 'upload.json')
    gw = up.get('gateway_event', {})
    down = read(folder / 'download.json')
    clean = read(folder / 'gateway-cleanup.json')
    passed = read(folder / 'summary.json')
    bound = next((r for r in up.get('records', []) if r.get('version') == 'r3-http-business-route-v1'
                  and r.get('ref') and r['ref'] == gw.get('route_ref')), {})
    hit = (gw.get('binding_ref') == binding == bound.get('binding_ref')
           and gw.get('service_id') == service == bound.get('service_id')
           and up.get('route') == route and gw.get('outcome') == 'response_received'
           and gw.get('event_id') and gw['event_id'] == up.get('client', {}).get('event_id')
           and gw.get('request_sha256') and gw['request_sha256'] == up.get('ingress', {}).get('sha256')
           and seconds(gw.get('recorded_at')) >= seconds(route['observed_at'])
           and gw.get('downstream_response_received') and gw.get('backend_status') == 200
           and up.get('ue_runtime_binding') == ue)
    if hit:
        events.append(event(gw['recorded_at'], 'user', '转发', f'{slot} · 网关收到{title}响应',
                            '网关请求绑定与下游 HTTP 200 回执一致', a, b, slot))
    if (hit and down.get('client', {}).get('status') == 200 and down.get('ue_runtime_binding') == ue
            and seconds(down.get('ended_at')) >= seconds(gw['recorded_at'])
            and down.get('bytes') and down.get('bytes') == down['client'].get('received_bytes')):
        verified = passed.get('passed') and passed.get('delivery_measurement_ref')
        events.append(event(down['ended_at'], 'user', '交付',
                            f"{slot} · {'交付核验通过' if verified else '下载完成'}",
                            f"接收 {down['bytes']:,} 字节 · " + ('交付测量报告' if verified else '下载回执'),
                            b, slot, slot))
    withdrawal = clean.get('withdrawal') or {}
    if clean.get('route_absent') and (withdrawal.get('state') == 'absent'
            and withdrawal.get('binding_ref') == binding and withdrawal.get('removed_route_ref')
            and withdrawal['removed_route_ref'] == bound.get('ref')
            and seconds(withdrawal.get('observed_at')) >= seconds(gw.get('recorded_at'))):
        events.append(event(clean['withdrawal']['observed_at'], 'user', '撤销',
                            f'{slot} · 临时引导已撤销', '网关清理回执', a, b, slot, 'withdrawn'))
    if clean:
        if events[-1]['kind'] != 'withdrawn':
            events.append(event(withdrawal.get('observed_at') or route['observed_at'], 'user', '异常', f'{slot} · 撤销回执未匹配',
                                '无法确认当前引导状态', slot=slot, kind='error'))
        return events, []
    return events, [dict(slot=slot, steps=[
        dict(id=a, functionId=gateway, label=names.get(gateway, '引导网关'), icon='network', subtitle='引导网关'),
        dict(id=b, functionId=fid, label=title, icon='chip', subtitle=targets[0])],
        kind='observed' if hit else 'configured', at=gw['recorded_at'] if hit else route['observed_at'],
        evidence='网关转发回执 · HTTP 200' if hit else '网关已安装规则，尚无转发回执')]


def declared_paths(folder, mapping, functions, names, chains=()):
    """Optional producer contract for explicit business hops. No DAG inference."""
    value = read(folder / 'network-paths.json')
    if value.get('version') != 1:
        return [], []
    routes, events, seen = [], [], set()
    for row in value.get('paths', [])[:32]:
        service, slot = row['service_id'], row['slot'].upper()
        kind, at = row['kind'], row['at']
        if (kind not in ('planned', 'configured', 'observed', 'withdrawn')
                or not all(re.fullmatch(r'[\w.-]{1,80}', s) for s in (service, slot))
                or not 0 < seconds(at) <= time.time() + 15):
            raise ValueError('invalid observation identity')
        if (slot, service) in seen:
            raise ValueError('ambiguous service identity')
        seen.add((slot, service))
        hops = row['hops']
        if not isinstance(hops, list) or not 2 <= len(hops) <= 32 or not all(re.fullmatch(r'[\w.-]{1,80}', s) for s in hops):
            raise ValueError('invalid path')
        # One evidence reference for each hop pair. Never promote a plan/installation to traffic.
        refs = row.get('evidence_refs', [])
        if kind != 'planned' and (len(refs) != len(hops)-1 or not all(
                re.fullmatch(r'sha256:[a-f0-9]{64}', ref) for ref in refs)):
            raise ValueError('missing per-link receipt')
        title = next((c['label'] for c in chains if (c['slot'] or '').upper() == slot and c['service'] == service), '')
        steps = [dict(id=f'{slot}/{service}/{i}', functionId=fid, label=names.get(fid, fid), subtitle=service, serviceLabel=title,
                      details={'功能标识': fid, '业务标识': service}) for i, fid in enumerate(hops)]
        label = {'observed':'转发', 'configured':'配置', 'planned':'规划', 'withdrawn':'撤销'}[kind]
        for i, (a,b) in enumerate(zip(steps, steps[1:])):
            ev = event(at, 'user', label, f'{slot} · {a["label"]} → {b["label"]}',
                       '业务提供方回执 · ' + refs[i] if kind != 'planned' else '业务提供方规划',
                       a['id'], b['id'], slot, kind)
            events.append(dict(ev, service=service))
        if kind != 'withdrawn':
            routes.append(dict(slot=slot, service=service, steps=steps, kind=kind, at=at,
                               evidence='业务提供方上报 · ' + label, refs=refs))
    return events, routes


def http_receipts(folder, mapping, functions, names, chains=()):
    events, paths = [], []
    for sub in folder.glob('video-e2e-*'):
        if sub.is_dir() and not sub.is_symlink():
            rows, routes = route_evidence(sub, mapping, functions, names)
            if rows and chains:
                bind_receipts(chains, rows, routes)
            events.extend(rows)
            paths.extend(routes)
    return events, paths


def bind_receipts(chains, events, paths):
    """One verification folder uses its own temporary ID, independent of the plan."""
    binding = events[0]
    pair = [binding[k].partition('/')[2] for k in ('source', 'target')]
    matches = []
    for chain in chains:
        if (chain['slot'] or '').upper() != binding['slot']:
            continue
        ids = [s['functionId'] for s in chain['steps']]
        if any(ids[i:i+2] == pair for i in range(len(ids)-1)):
            matches.append(chain)
    if len(matches) != 1:
        return
    chain = matches[0]
    for item in events + paths:
        item['service'] = chain['service']
    for route in paths:
        for step in route['steps']:
            step['serviceLabel'] = chain['label']


def attach_instances(graph, pods, functions):
    """Pod readiness describes the function instance, never its forwarding state."""
    for n in graph.nodes.values():
        fid = n.get('functionId')
        if not fid:
            continue
        spec = functions.get(fid, {})
        kind = spec.get('kind')
        unique_kind = kind and sum(f.get('kind') == kind for f in functions.values()) == 1
        candidates = []
        for pod in pods:
            if n.get('plannedNode') and pod.get('node') != n['plannedNode']:
                continue
            labels = pod.get('labels') or {}
            if labels.get('r3.cnf/function-id'):
                if labels['r3.cnf/function-id'] != fid:
                    continue
            elif not unique_kind or labels.get('r3.cnf/function-kind') != kind:
                continue
            candidates.append(pod)
        if len(candidates) == 1:
            graph.node(n['id'], n['label'], pod=candidates[0])
        if spec.get('location'):
            n['details']['功能位置'] = spec['location']


SOURCES = (declared_paths, http_receipts)


def apply_paths(g, paths):
    for route in paths:
        steps, slot = route['steps'], route['slot']
        kind = route['kind']
        g.path(steps, kind, route['evidence'], slot=slot, at=route['at'], service=route.get('service', ''),
               label={'observed':'已转发', 'configured':'已配置', 'planned':'规划'}[kind])
        if kind != 'planned' and route.get('refs'):
            for link, ref in zip(g.edges[-len(steps)+1:], route['refs']):
                link['details']['提供方证据引用'] = ref
        entry = g.link('UPF', steps[0]['id'], 'N6', 'reference', '出口逻辑关系，未按业务逐包核验。', slot=slot)
        if entry and route.get('service'):
            entry['service'] = route['service']


def summary_events(report):
    live = report.get('live_execution') or {}
    at = report['recorded_at']
    for check in live.get('steer_checks', []):
        slot = check['slot'].upper()
        if check.get('status') == 'ready':
            service = check.get('service_id', '')
            yield dict(event(at, 'user', '网关', f'{slot} · 引导网关就绪',
                             '网关健康检查通过，尚不能证明引导规则已安装或流量已转发。时间取自执行报告。',
                             slot=slot, kind='ready', key=service), service=service)
    actions = {'reused': '复用已有保障策略', 'updated': '更新保障策略', 'created': '新建保障策略'}
    for step in live.get('steps', []):
        slot = step['slot'].upper()
        ok = step.get('verified_installed') is True
        action = actions.get(step.get('policy_action'))
        key = step.get('service_id', '')
        if action and step.get('apply_status') == 'completed':
            yield event(at, 'control', '策略', f'{slot} · {action}',
                        '执行报告中的策略操作，时间为报告记录时间。', slot=slot, kind='action', key=key)
        target = ' · '.join(f'{op} {step[k]} Mbps' for k, op in (('min_mbps', '≥'), ('max_mbps', '≤'))
                            if number(step.get(k)))
        yield event(at, 'control', '保障', f"{slot} · 下行 {target} · {'生效已核验' if ok else '未确认'}",
                    '已检查保障策略安装状态，时间取自执行报告，不代表实测速率。', target='UPF', slot=slot,
                    kind='configured' if ok else 'error', key=key)
    for m in live.get('measurements', []):
        rate = (m.get('metrics') or {}).get('received_mbps')
        if number(rate):
            slot = m['slot'].upper()
            yield event(at, 'user', '测速', f'{slot} · 下行 {rate:.3f} Mbps',
                        'iperf3 接收端 · 报告记录时间，非视频码率', target=slot, slot=slot,
                        kind='observed' if m.get('conclusion') == 'met' else 'error')
    for item in live.get('cleanup', []):
        if item.get('action') == 'withdraw':
            yield event(at, 'control', '撤销', '执行保障撤销', '撤场报告 · 报告记录时间', target='UPF',
                        kind='withdrawn')
