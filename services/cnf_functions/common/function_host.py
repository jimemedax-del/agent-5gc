"""Actual host/process identities shared by standalone function workers."""
import hashlib
import os
from pathlib import Path
import socket
import sys
from uuid import uuid4

from services.cnf_functions.common.function_instance import now


def private_record(store, version, content, evidence_refs=()):
    schema = {'type': 'object', 'properties': {k: {'const': v} for k, v in content.items()},
              'required': list(content), 'additionalProperties': False}
    return store.put({'version': version, 'schema': schema, 'content': content,
                      'evidence_refs': list(evidence_refs)})


def worker_identity(store, implementation_ref, entry):
    machine = Path('/etc/machine-id')
    host = private_record(store, 'r3-function-host-v1', {'hostname': socket.gethostname(),
        'machine_id_sha256': hashlib.sha256(machine.read_bytes()).hexdigest() if machine.is_file() else None})
    stat = Path('/proc/self/stat')
    worker = private_record(store, 'r3-function-host-worker-v1', {'host_ref': host['ref'],
        'pid': os.getpid(), 'process_start_ticks': stat.read_text().rsplit(')', 1)[1].split()[19] if stat.is_file() else None,
        'nonce': uuid4().hex, 'implementation_ref': implementation_ref, 'entry': str(Path(entry).resolve()),
        'python': sys.version, 'observed_at': now()}, [host['ref'], implementation_ref])
    return {'type': 'host_worker', 'host_ref': host['ref'], 'worker_ref': worker['ref'],
            'release_ref': implementation_ref}, [host, worker]
