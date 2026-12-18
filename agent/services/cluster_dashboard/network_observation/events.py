"""Bounded local history. Each atomic snapshot includes its own event timeline."""
from collections import deque
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from threading import Lock
import time
import uuid

from .topology import seconds

KEY = re.compile(r'[a-f0-9]{24}')
MAX_FRAME = 512 * 1024


def job_event(row, job_id):
    """Receipt identity includes its job, even for repeated identical reports."""
    uid = sha256(f"{job_id}/{row['id']}".encode()).hexdigest()[:20]
    return dict(row, id=uid, jobId=job_id)


def concurrent_event(row, jobs):
    """A log or tunnel sample can establish timing but not ownership."""
    seen = seconds(row.get('seenAt'))
    source = seconds(row['at'])
    if not seen or abs(source - seen) > 15:
        return row
    for job in reversed(jobs):
        start = seconds(job.get('startedAt'))
        end = seconds(job.get('finishedAt'))
        if not start or seen < start:
            continue
        # A final log poll can finish after the job. Require an in-window
        # source timestamp for that short grace period.
        within = (seen <= end or (source <= end and seen <= end + 5)) if end else job['status'] == 'running'
        if start <= source and within:
            return dict(row, duringJobId=job['id'])
        # A later job had already started at collection time. Don't reach
        # back into the previous job's grace period.
        break
    return row


class History:
    def __init__(self, root, limit=480, capacity=64 * 1024 * 1024, days=7):
        self.path = Path(root) / 'snapshots'
        self.limit, self.capacity, self.ttl = limit, capacity, days * 86400
        self.entries = deque()
        self.lock = Lock()
        self.last = None
        self.last_at = 0
        if self.path.is_dir():
            for f in self.path.glob('*.json'):
                if KEY.fullmatch(f.stem) and not f.is_symlink():
                    try:
                        self._index(f, self._load(f))
                    except (ValueError, KeyError, TypeError, OSError):
                        continue
            # Several writes may share the same filesystem timestamp on Windows.
            # Keep older snapshots readable even when they predate the sequence.
            self.entries = deque(sorted(self.entries, key=lambda row: (row['saved'], row['sequence'])))
            self.prune()

    def _load(self, path):
        if path.is_symlink() or path.stat().st_size > MAX_FRAME:
            raise ValueError('oversized frame')
        payload = path.read_bytes()
        if sha256(payload).hexdigest()[:24] != path.stem:
            raise ValueError('invalid frame')
        return json.loads(payload)

    def _index(self, path, frame):
        sequence = frame.get('snapshotSequence', 0)
        if type(sequence) is not int:
            raise ValueError('invalid snapshot sequence')
        # Only index observations whose endpoint pair existed in this snapshot.
        def receipt(e):
            return e.get('jobId'), e['source'], e['target'], e['kind'], e['at']

        links = {receipt(e) for e in frame['user']['edges']}
        matches = [e['id'] for e in frame['events'] if e['plane'] == 'user'
                   and receipt(e) in links]
        # Do not infer ownership from the cumulative event list.
        jobs = frame.get('snapshotJobs')
        if jobs is None and frame.get('activity'):
            jobs = [frame['activity']]
        self.entries.append(dict(id=path.stem, at=frame['at'], label=frame['label'], jobs=jobs,
                                 matches=matches, sequence=sequence,
                                 size=path.stat().st_size, saved=path.stat().st_mtime))

    def prune(self):
        total = sum(x['size'] for x in self.entries)
        while self.entries and (len(self.entries) > self.limit or total > self.capacity
                                or self.entries[0]['saved'] < time.time() - self.ttl):
            old = self.entries[0]
            (self.path / (old['id'] + '.json')).unlink(missing_ok=True)
            total -= self.entries.popleft()['size']

    def save(self, frame):
        # Ignore collection clocks for unchanged idle periods.
        signature = (frame['label'], frame.get('activity'), frame.get('job'), [e['id'] for e in frame['events']], frame['issues'],
                     [(n['id'], n['ready'], n['pod']) for k in ('user', 'control') for n in frame[k]['nodes']],
                     [(e['id'], e['kind'], e['forward'], e['reverse']) for e in frame['user']['edges']])
        transition = any(j.get('status') != 'running' for j in frame.get('snapshotJobs', []))
        heartbeat = 5 if frame.get('activity') else 300
        if not transition and signature == self.last and time.monotonic() - self.last_at < heartbeat:
            return
        # The observer has a single writer. Keep its archive order out of the live frame.
        frame = dict(frame, snapshotSequence=self.entries[-1]['sequence'] + 1 if self.entries else 1)
        payload = json.dumps(frame, ensure_ascii=False, allow_nan=False).encode()
        if len(payload) > MAX_FRAME:
            raise ValueError('oversized frame')
        self.path.mkdir(parents=True, exist_ok=True)
        name = sha256(payload).hexdigest()[:24]
        path = self.path / (name + '.json')
        tmp = self.path / (uuid.uuid4().hex + '.tmp')
        try:
            tmp.write_bytes(payload)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        with self.lock:
            self._index(path, frame)
            self.prune()
        self.last, self.last_at = signature, time.monotonic()

    def list(self):
        with self.lock:
            return [{k: row[k] for k in ('id', 'at', 'label', 'matches', 'jobs')} for row in reversed(self.entries)]

    def get(self, key):
        with self.lock:
            if KEY.fullmatch(key) and any(item['id'] == key for item in self.entries):
                return self._load(self.path / (key + '.json'))


class Timeline:
    def __init__(self):
        self.events = {}

    def merge(self, rows):
        for row in rows:
            if time.time() - 7 * 86400 < seconds(row['at']) < time.time() + 60:
                self.events.setdefault(row['id'], row)
        self.events = {k: e for k, e in self.events.items() if seconds(e['at']) > time.time() - 7 * 86400}
        ordered = sorted(self.events.values(), key=lambda e: seconds(e['at']), reverse=True)[:180]
        self.events = {e['id']: e for e in ordered}
        return ordered
