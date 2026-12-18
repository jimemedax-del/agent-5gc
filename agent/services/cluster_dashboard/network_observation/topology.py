"""Small common wire model. Only adapters know about individual protocols."""
from datetime import datetime, timezone
from hashlib import sha256
import math


def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def seconds(value):
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (AttributeError, ValueError, OverflowError, TypeError):
        return 0


def number(value):
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def event(at, plane, category, title, evidence, source='', target='', slot='', kind='observed', key=''):
    identity = (at, plane, category, title, evidence, source, target, slot, kind, key)
    return dict(id=sha256(repr(identity).encode()).hexdigest()[:20], at=at, seenAt=now(), plane=plane,
                category=category, title=title, evidence=evidence, source=source, target=target,
                slot=slot, kind=kind)


class Graph:
    """Stable logical IDs; do not infer traffic edges from scheduling dependencies."""
    def __init__(self):
        self.nodes = {}
        self.edges = []
        self.job_id = None

    def node(self, uid, label, icon='box', *, subtitle='', details=None, pod=None, slot=''):
        if uid not in self.nodes:
            self.nodes[uid] = dict(id=uid, label=label, icon=icon, subtitle=subtitle, slot=slot,
                                   details={}, ready=None, pod=None)
        n = self.nodes[uid]
        if pod:
            n.update(ready=pod.get('ready'), pod=pod['id'])
            n['details'].update({'Pod': pod['name'], '所在节点': pod.get('node'), 'Pod IP': pod.get('ip')})
        n['details'].update(details or {})
        if subtitle:
            n['subtitle'] = subtitle
        return n

    def link(self, source, target, label, kind, evidence, *, slot='', forward=False,
             reverse=False, details=None, at=None):
        if source == target or source not in self.nodes or target not in self.nodes:
            return
        uid = f'{source}>{target}:{slot}:{label}'
        edge = dict(id=uid, source=source, target=target, label=label, kind=kind,
                    slot=slot, forward=forward, reverse=reverse, evidence=evidence,
                    details=details or {}, at=at)
        if self.job_id:
            edge['jobId'] = self.job_id
        self.edges.append(edge)
        return edge

    def path(self, steps, kind, evidence, *, slot='', at=None, label='', service=''):
        """Accept explicit ordered hops, including previously unknown registered functions."""
        for step in steps:
            n = self.node(step['id'], step['label'], step.get('icon', 'box'),
                          subtitle=step.get('subtitle', ''), details=step.get('details'), slot=slot)
            if 'icon' in step:
                n['icon'] = step['icon']
            if service and n['slot'] == slot:
                n['service'] = service
            if step.get('functionId'):
                n.update(functionId=step['functionId'], serviceLabel=step.get('serviceLabel',''),
                         plannedNode=step.get('node'))
        for a, b in zip(steps, steps[1:]):
            link = self.link(a['id'], b['id'], label, kind, evidence, slot=slot,
                             at=at, forward=kind == 'observed')
            if link and service:
                link['service'] = service

    def export(self):
        return dict(nodes=list(self.nodes.values()), edges=self.edges)
