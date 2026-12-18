"""Read-only network projection. Slow sources never block dashboard requests."""
import logging
import re
import threading
import time

from . import control_plane, user_plane
from .events import History, Timeline, concurrent_event, job_event
from .topology import event, now, number, seconds

LOG = logging.getLogger(__name__)


def stage_records(job):
    """Use the executor's state, including stages shorter than a sampling tick."""
    return [dict(id=s['id'], status=s['status'],
                 elapsedMs=s['elapsedMs'] if number(s.get('elapsedMs')) else None)
            for s in job.get('stages', [])]


class Observer:
    def __init__(self, store, config, names):
        self.store = store
        self.functions = config.section('functions')
        self.mapping = config.section('live').get('ue_map', {})
        self.names = names
        self.root = config.local_path('state_dir')
        self.logs = control_plane.LogReader(config.local_path('kubeconfig'))
        self.timeline = Timeline()
        self.latest = self.history = None
        self.log_state = ([], [] if store.source == 'replay' else ['正在读取信令日志'])
        self.changed = {}
        self.plan_times = {}
        self.path_receipts = {}
        self.report_rows = {}
        self.error = None
        self.archive_error = None
        self.traffic = user_plane.TunnelReader(config.local_path('kubeconfig'))
        self.samples = {}

    def start(self):
        for target in (self.loop, self.sources, self.tunnels):
            threading.Thread(target=target, name='observation-' + target.__name__, daemon=True).start()

    def sources(self):
        """Only look at Pods already discovered by the configured collector."""
        while not self.store.stop.wait(1 if self.active() else 4):
            data = self.current()
            if not data or self.store.source == 'replay':
                continue
            try:
                self.log_state = self.logs.collect(data['pods'])
            except Exception:
                self.log_state = ([], ['信令日志暂不可用'])

    def active(self):
        return bool(not self.error and self.latest and self.latest.get('activity'))

    def tunnels(self):
        while not self.store.stop.wait(1):
            data = self.current()
            if not data or self.store.source == 'replay':
                self.samples = {}
                continue
            try:
                state = self.store.agent.state()
                if state['clusterBusy'] or state['resident'].get('active'):
                    self.samples = self.traffic.sample(data['pods'], self.mapping)
                else:
                    self.samples = {}
                    self.traffic.previous.clear()
            except Exception:
                self.samples = {}
                self.store.stop.wait(5)

    def current(self):
        status = self.store.state()
        data = status['data']
        if status['error'] or not data:
            return None
        if status['source'] != 'replay' and time.time() - seconds(data['observedAt']) > max(60, status['intervalSeconds']*2 + 10):
            return None
        return data

    def loop(self):
        if self.store.source != 'replay':
            try:
                self.history = History(self.root / 'network-observation')
                previous = self.history.list()
                if previous:
                    self.timeline.merge(self.history.get(previous[0]['id'])['events'])
            except Exception:
                self.archive_error = '历史记录不可用'
        while not self.store.stop.is_set():
            try:
                self.refresh()
            except Exception:
                LOG.exception('network observation unavailable')
                self.error = '网络观测更新失败'
            self.store.stop.wait(0.35 if self.active() else 1)

    def refresh(self):
        data = self.current()
        if not data:
            self.error = '集群采样中断或等待首次采集'
            return
        replay = self.store.source == 'replay'
        state = {} if replay else self.store.agent.state()
        resident = state.get('resident', {})
        user = user_plane.base(data, self.mapping, resident)
        control = control_plane.build(data['pods'], live=not replay)
        rows, log_issues = self.log_state
        issues, rows = list(log_issues), list(rows)
        label = '网络快照'
        if not replay:
            rows += user_plane.traffic_events(user, self.samples)
        jobs = [j for j in state.get('turns', []) if j['mode'] == 'live'
                and re.fullmatch('[0-9a-f]{12,32}', j['id'])]
        runs = [dict(id=j['id'], turnIndex=j.get('turnIndex'), startedAt=j.get('createdAt'),
                     finishedAt=j.get('finishedAt'), status=j['status'], retentionState=j['retentionState'])
                for j in jobs]
        rows = [concurrent_event(row, runs) for row in rows]
        # A log read may complete between the last running poll and the next
        # idle one. Never attach another task's graph to an earlier job.
        final_logs = bool(runs and time.time() - seconds(runs[-1]['finishedAt']) <= 6 and any(
            row.get('duringJobId') == runs[-1]['id'] and row['id'] not in self.timeline.events
            for row in rows))
        snapshot_jobs = []
        activity = None
        for job, run in zip(jobs, runs):
            jid, status = job['id'], job['status']
            marker = (status, job['phase'], job['retentionState'])
            directory = self.root / 'agent-live-evidence' / jid
            chains = job.get('serviceChains', [])
            retained = job['retentionState'] in ('pending_choice', 'retained') and job.get('passed') is not False
            capture = status == 'running' or self.changed.get(jid) != marker or (final_logs and jid == runs[-1]['id'])
            if not capture and not retained:
                continue
            if capture:
                snapshot_jobs.append(run)
            user.job_id = jid
            job_rows = list(control_plane.exchanges(job.get('controlSignals', [])))
            if status == 'running':
                label = '业务编排中'
                stage = next((s for s in job['stages'] if s['status'] == 'running'), {})
                # Keep the projection small. Never include prompts, tokens or the full job.
                activity = dict(id=jid, startedAt=job.get('createdAt'), stage=stage.get('id') or job['phase'],
                                index=stage.get('index'), total=len(job['stages']))
            try:
                if chains or not (directory / 'network-paths.json').is_file():
                    plans = user_plane.plan(user, job, self.names, self.functions,
                                            draw=status == 'running' or retained, observed_at=self.plan_times.get(jid) or now())
                    if plans:
                        self.plan_times[jid] = plans[0]['at']
                        job_rows.extend(plans)
                for reader in user_plane.SOURCES:
                    events, paths = reader(directory, self.mapping, self.functions, self.names, chains)
                    job_rows.extend(events)
                    if status == 'running' or retained:
                        replacements = paths + [e for e in events if e['kind'] == 'withdrawn']
                        for slot, service in {(r['slot'], r.get('service', '')) for r in replacements}:
                            user_plane.withdraw_plan(user, slot, service)
                        user_plane.apply_paths(user, paths)
                        if paths:
                            label = {'observed':'业务转发', 'configured':'引导已配置',
                                     'planned':'业务规划'}[paths[0]['kind']]
                        if events and not paths:
                            label = '业务路径已撤销' if events[-1]['kind'] == 'withdrawn' else '回执待核对'
                if status != 'running':
                    if capture or jid not in self.report_rows:
                        report = user_plane.read(directory / 'summary.json')
                        if report:
                            self.report_rows[jid] = list(user_plane.summary_events(report))
                            if 'serviceChains' not in job:
                                for row in self.report_rows[jid]:
                                    row.pop('service', None)
                    job_rows.extend(self.report_rows.get(jid, []))
            except (ValueError, TypeError, OSError, AttributeError, KeyError):
                issues.append('部分业务回执暂不可读')
                continue
            if self.changed.get(jid) != marker and job['retentionState'] == 'reset':
                job_rows.append(event(now(), 'control', '撤销', '业务已撤场', '观测到编排器撤场状态', kind='withdrawn', key=jid))
            tagged = [job_event(row, jid) for row in job_rows]
            if retained:
                # The bounded timeline can evict old receipts while a path
                # remains installed. Eviction does not start a new snapshot.
                keys = frozenset(row['id'] for row in tagged)
                if not capture and keys != self.path_receipts.get(jid):
                    snapshot_jobs.append(run)
                self.path_receipts[jid] = keys
            rows.extend(tagged)
            self.changed[jid] = marker
        self.changed = {j['id']: self.changed[j['id']] for j in jobs if j['id'] in self.changed}
        self.plan_times = {jid: at for jid, at in self.plan_times.items() if jid in self.changed}
        self.path_receipts = {jid: keys for jid, keys in self.path_receipts.items() if jid in self.changed}
        self.report_rows = {jid: rows for jid, rows in self.report_rows.items() if jid in self.changed}
        if resident.get('active') and label == '网络快照':
            label = '策略驻留'
        if self.archive_error:
            issues.append(self.archive_error)
        stamp = data['observedAt'] if replay else now()
        events = self.timeline.merge(rows)
        if any(abs(seconds(e['at'])-seconds(e['seenAt'])) > 3 for e in events
               if e.get('seenAt') and abs(seconds(stamp)-seconds(e['seenAt'])) < 10
               and abs(seconds(e['at'])-seconds(e['seenAt'])) < 20):
            issues.append('事件与采集时间存在偏差，请以来源时间核对信令')
        # Keep progress separate from network events and from the compact history index.
        latest_job = dict(runs[-1], stages=stage_records(jobs[-1])) if runs else None
        user_plane.attach_instances(user, data['pods'], self.functions)
        frame = dict(at=stamp, observedAt=data['observedAt'], user=dict(user.export(), chainVersion=1), control=control, activity=activity,
                     job=latest_job, snapshotJobs=snapshot_jobs,
                     events=events, label=label, issues=issues, replay=replay)
        self.latest, self.error = frame, None
        if self.history:
            try:
                self.history.save(frame)
                self.archive_error = None
            except (OSError, ValueError):
                self.archive_error = '快照写入失败'

    def get(self, key):
        if key == 'current':
            return 200, {'frame': self.latest, 'error': self.error}
        if key == 'history':
            return 200, {'entries': self.history.list() if self.history else []}
        if self.history:
            try:
                frame = self.history.get(key)
                if frame:
                    return 200, {'frame': dict(frame, replay=True)}
            except (OSError, ValueError):
                pass
        return 404, {'error': '快照不存在或已过期'}
