"""Local function-instance journal and immutable inputs; no model dependency.

The instance directory is operator-owned. Referenced objects are installed by
the trusted caller, never fetched from arbitrary URLs or interpreted as code.
"""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading

from services.cnf_functions.common.traffic_capture import reference


def now():
    return datetime.now(timezone.utc).isoformat()


def instant(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError('Time must include a timezone')
    return result


def exact(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError('Object keys differ from the registered contract')


def strings(value, *, nonempty=False):
    if not isinstance(value, list) or any(not isinstance(v, str) or not v for v in value):
        raise ValueError('Expected an array of nonempty references or identifiers')
    if len(value) != len(set(value)) or nonempty and not value:
        raise ValueError('Array must be unique and satisfy its nonempty requirement')


class RecordStore:
    def __init__(self, directory):
        self.root = Path(directory).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / 'blobs').mkdir(exist_ok=True)
        with closing(self.connect()) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS records(ref TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS aliases(ref TEXT PRIMARY KEY, target_ref TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS tasks(
                    task_id TEXT PRIMARY KEY, request_ref TEXT NOT NULL,
                    status TEXT NOT NULL, result_ref TEXT);
            ''')
            db.commit()

    def connect(self):
        return sqlite3.connect(self.root / 'records.sqlite', timeout=20)

    def put(self, value):
        body = {k: v for k, v in value.items() if k != 'ref'}
        ref = reference(body)
        if 'ref' in value and value['ref'] != ref:
            raise ValueError('Record reference does not match immutable content')
        body['ref'] = ref
        encoded = json.dumps(body, sort_keys=True, separators=(',', ':'), allow_nan=False)
        with closing(self.connect()) as db:
            db.execute('INSERT OR IGNORE INTO records VALUES(?,?)', (ref, encoded))
            actual = db.execute('SELECT body FROM records WHERE ref=?', (ref,)).fetchone()[0]
            if actual != encoded:
                raise ValueError('Immutable record conflict')
            db.commit()
        return body

    def get(self, ref, version=None):
        with closing(self.connect()) as db:
            row = db.execute('SELECT body FROM records WHERE ref=?', (ref,)).fetchone()
            if row is None:
                alias = db.execute('SELECT target_ref FROM aliases WHERE ref=?', (ref,)).fetchone()
                if alias:
                    row = db.execute('SELECT body FROM records WHERE ref=?', (alias[0],)).fetchone()
        if row is None:
            raise ValueError('Referenced record is unavailable')
        value = json.loads(row[0])
        if value['ref'] != reference({k: v for k, v in value.items() if k != 'ref'}):
            raise ValueError('Stored record integrity failure')
        if version is not None and value.get('version') != version:
            raise ValueError('Referenced record has an unexpected version')
        value['ref'] = ref
        return value

    def bind(self, name, value):
        """Bind a predeclared profile identity once, avoiding ref cycles in schemas."""
        if not isinstance(name, str) or not re.fullmatch(r'r3:[a-z-]+:[a-f0-9]{64}', name):
            raise ValueError('Invalid operator-owned immutable identity')
        body = self.put(value)
        with closing(self.connect()) as db:
            db.execute('INSERT OR IGNORE INTO aliases VALUES(?,?)', (name, body['ref']))
            if db.execute('SELECT target_ref FROM aliases WHERE ref=?', (name,)).fetchone()[0] != body['ref']:
                raise ValueError('Named immutable profile already has different content')
            db.commit()
        return self.get(name)

    def blob(self, data):
        if not isinstance(data, bytes):
            raise ValueError('Blob must contain actual bytes')
        digest = hashlib.sha256(data).hexdigest()
        path = self.root / 'blobs' / digest
        try:
            with path.open('xb') as stream:
                stream.write(data)
        except FileExistsError:
            if path.read_bytes() != data:
                raise ValueError('Immutable blob conflict')
        return self.put({'version': 'r3-function-blob-v1', 'sha256': digest, 'bytes': len(data)})['ref']

    def read_blob(self, ref, limit):
        item = self.get(ref, 'r3-function-blob-v1')
        if not re.fullmatch('[a-f0-9]{64}', item['sha256']) or type(item['bytes']) is not int or not 0 <= item['bytes'] <= limit:
            raise ValueError('Blob exceeds its registered scope')
        path = self.root / 'blobs' / item['sha256']
        with path.open('rb') as stream:
            data = stream.read(limit + 1)
        if len(data) != item['bytes'] or hashlib.sha256(data).hexdigest() != item['sha256']:
            raise ValueError('Captured blob is incomplete or changed')
        return data


COMMON = {'version', 'ref', 'task_id', 'operation_id', 'service_id', 'execution_context_ref'}
PROFILE = {'implementation_ref', 'configuration_ref', 'input_contract_ref', 'output_contract_ref',
           'configuration_contract_ref', 'capability_contract_ref'}


def validate_request(request, kind, fields):
    exact(request, COMMON | set(fields))
    if request['version'] != 'r3-' + kind.replace('_', '-') + '-request-v1':
        raise ValueError('Unexpected function request version')
    for key in ['ref', 'task_id']:
        if not isinstance(request[key], str) or not request[key]:
            raise ValueError('Missing request identity')
    for key in ['operation_id', 'service_id', 'execution_context_ref']:
        if request[key] is not None and (not isinstance(request[key], str) or not request[key]):
            raise ValueError('Invalid optional request identity')
    if request['ref'] != reference({k: v for k, v in request.items() if k != 'ref'}):
        raise ValueError('Request reference differs from its body')


def check_profile(store, request, kind, extra=()):
    projection = request['profile']
    exact(projection, PROFILE | set(extra))
    profile = store.get(request['profile_ref'], 'r3-function-profile-v1')
    exact(profile, {'version', 'ref', 'kind'} | PROFILE | set(extra))
    if profile['kind'] != kind or projection != {k: profile[k] for k in projection}:
        raise ValueError('Profile projection differs from its registered definition')
    for key in PROFILE:
        if not isinstance(profile[key], str) or not profile[key]:
            raise ValueError('Profile contract is incomplete')
        store.get(profile[key])
    for role in ('input', 'output'):
        contract = store.get(profile[role + '_contract_ref'], 'r3-message-contract-v1')
        expected = 'r3-' + kind.replace('_', '-') + ('-request-v1' if role == 'input' else '-result-v1')
        if contract['message_version'] != expected:
            raise ValueError('Selected message contract has another function role')
    selector = store.get(profile['configuration_contract_ref'], 'r3-profile-selector-contract-v1')
    if request['profile_ref'] not in selector['allowed_profile_refs']:
        raise ValueError('Selected profile is not allowed by its configuration contract')
    capability = store.get(profile['capability_contract_ref'], 'r3-capability-contract-v1')
    for key in ['input_contract_ref', 'output_contract_ref', 'configuration_contract_ref']:
        if capability[key] != profile[key]:
            raise ValueError('Capability contract is bound to another function profile')
    return profile


class FunctionInstance:
    def __init__(self, store, implementation_ref, kind, handler):
        self.store, self.implementation_ref = store, implementation_ref
        self.kind, self.handler = kind, handler
        self.running = set()
        self.guard = threading.Lock()

    def invoke(self, request):
        self.handler.validate(request)
        # Persist the request and claim before doing any work. A lost response
        # is queried by the same task ID; an interrupted claim is not replayed.
        self.store.put(request)
        with self.guard:
            with closing(self.store.connect()) as db:
                db.execute('BEGIN IMMEDIATE')
                prior = db.execute('SELECT request_ref,status,result_ref FROM tasks WHERE task_id=?',
                                   (request['task_id'],)).fetchone()
                if prior:
                    if prior[0] != request['ref']:
                        raise ValueError('Task identifier is already bound to another request')
                    if prior[2]:
                        return self.store.get(prior[2])
                    return {'version': 'r3-function-task-status-v1', 'task_id': request['task_id'],
                            'request_ref': request['ref'], 'status': 'running' if request['task_id'] in self.running else 'unknown',
                            'reason': 'No final receipt yet; query/reconcile, do not replay'}
                db.execute('INSERT INTO tasks VALUES(?,?,?,NULL)', (request['task_id'], request['ref'], 'running'))
                db.commit()
            self.running.add(request['task_id'])
        try:
            try:
                result, evidence = self.handler.execute(request, self.store, self.implementation_ref)
                status, error = 'completed', None
            except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
                result = None
                status, error = 'failed', {'code': type(exc).__name__, 'message': str(exc)}
                evidence = [self.store.put({'version': 'r3-function-failure-evidence-v1',
                    'request_ref': request['ref'], 'implementation_ref': self.implementation_ref,
                    'error': error, 'recorded_at': now()})['ref']]
            receipt = self.store.put({'version': 'r3-' + self.kind.replace('_', '-') + '-result-v1',
                'request_ref': request['ref'], 'task_id': request['task_id'],
                'operation_id': request['operation_id'], 'service_id': request['service_id'],
                'status': status, 'change_state': 'none', 'result': result, 'error': error,
                'recorded_at': now(), 'evidence_refs': evidence})
            with closing(self.store.connect()) as db:
                db.execute('UPDATE tasks SET status=?,result_ref=? WHERE task_id=?',
                           (status, receipt['ref'], request['task_id']))
                db.commit()
            return receipt
        finally:
            with self.guard:
                self.running.discard(request['task_id'])
