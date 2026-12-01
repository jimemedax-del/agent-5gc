"""Observe the actual limits of an already provisioned Linux worker cgroup.

These are worker execution bounds. They do not establish node admission
headroom, reserved CPU performance, or a business SLA.
"""
from fractions import Fraction
import os
from pathlib import Path

from services.cnf_functions.common.function_host import private_record
from services.cnf_functions.common.function_instance import now


def worker_limits(store, generation_ref, expected):
    lines = Path('/proc/self/cgroup').read_text().splitlines()
    unified = [line.split(':', 2)[2] for line in lines if line.startswith('0::')]
    if len(unified) != 1:
        raise ValueError('This worker requires observable cgroup v2 limits')
    path = (Path('/sys/fs/cgroup') / unified[0].lstrip('/')).resolve(strict=True)
    path.relative_to(Path('/sys/fs/cgroup').resolve())
    # Some user managers delegate memory/pids but no CPU controller. This
    # implementation also pins the worker before spawning threads/children;
    # observe that real affinity rather than treating CPUQuota metadata as a
    # kernel-enforced quota. No dedicated CPU performance is promised.
    affinity = sorted(os.sched_getaffinity(0))
    if len(affinity) != 1:
        raise ValueError('This profile requires a worker pinned to one logical CPU')
    quota_path = path / 'cpu.max'
    quota, period = quota_path.read_text().split() if quota_path.exists() else ('max', '100000')
    memory = (path / 'memory.max').read_text().strip()
    tasks = (path / 'pids.max').read_text().strip()
    if 'max' in (memory, tasks):
        raise ValueError('An unbounded worker cannot satisfy this execution profile')
    cpu = min(Fraction(len(affinity) * 1000), Fraction(int(quota) * 1000, int(period))) if quota != 'max' else Fraction(len(affinity) * 1000)
    if cpu.denominator != 1:
        raise ValueError('CPU guard cannot be expressed as exact integer millicores')
    actual = {'cpu_millicores': cpu.numerator, 'memory_bytes': int(memory), 'max_tasks': int(tasks)}
    if actual != expected:
        raise ValueError('Actual worker execution limits differ from its selected profile')
    return private_record(store, 'r3-function-worker-limits-v1', {
        'generation_ref': generation_ref, 'cgroup_path': str(path), 'limits': actual,
        'cpu_control': 'single_logical_cpu_affinity', 'cpu_affinity': affinity,
        'cgroup_cpu_quota': {'quota': quota, 'period': period} if quota_path.exists() else None,
        'observed_at': now(), 'node_admission_headroom_asserted': False,
        'cpu_performance_reservation_asserted': False}, [generation_ref])
