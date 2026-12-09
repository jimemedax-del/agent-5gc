"""Read-only cluster and R3 function instance perception (2.2.1).

Aggregates:
  - Dashboard /api/state (nodes & cluster readiness)
  - Four verified R3 host_worker instances via loopback HTTP over SSH:
      VM1: identify (:8775), steer (:8777), assure (:8783)
      VM3: video (:8781)
Produces an immutable r3-observation-v1 snapshot without mutating cluster state.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable
from urllib.request import ProxyHandler, build_opener

from ..runtime.http import NoRedirect
from ..runtime.configuration import runtime_configuration
from .catalog import R3_INSTANCE_ENDPOINTS, build_r3_catalog
from .contracts import (
    CapacityItem,
    FunctionCatalog,
    InstanceItem,
    NodeItem,
    NodePressure,
    ObservationCollection,
    ObservationSnapshot,
    make_ref,
)

CLUSTER_REF = runtime_configuration().section('cluster')['reference']
DEFAULT_DASHBOARD_URL = runtime_configuration().dashboard_url + '/api/state'
NODE_LOCATIONS = {name: tuple(locations) for name, locations in runtime_configuration().section('cluster')['node_locations'].items()}

RemoteHttpFetcher = Callable[[str, str, float], dict[str, Any]]
RemoteBatchFetcher = Callable[[str, dict[str, str], float], dict[str, dict[str, Any]]]
DashboardFetcher = Callable[[str, float], dict[str, Any]]

_REMOTE_BATCH_TEMPLATE = """import json, sys, urllib.request
payload = json.loads(__PAYLOAD_LITERAL__)
timeout = float(payload.get("timeout", 15.0))
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
out = {}
for fid, url in payload["urls"].items():
    try:
        req = urllib.request.Request(url, method="GET")
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if fid == "native-assurance" and isinstance(data, dict):
            inst_id = (data.get("instance") or {}).get("instance_id")
            if inst_id:
                try:
                    import pathlib, sqlite3
                    db_path = pathlib.Path("/home/lhm/.work/r3-functions/assure/instances") / inst_id / "records.sqlite"
                    if db_path.is_file():
                        allocs = []
                        with sqlite3.connect(str(db_path)) as db:
                            rows = db.execute("SELECT b.service_id, b.binding_ref, h.private_ref FROM assure_bindings b JOIN assure_heads h ON b.binding_ref = h.binding_ref").fetchall()
                            for sid, bref, pref in rows:
                                b_row = db.execute("SELECT body FROM records WHERE ref=?", (bref,)).fetchone()
                                p_row = db.execute("SELECT body FROM records WHERE ref=?", (pref,)).fetchone()
                                if b_row and p_row:
                                    b_c = json.loads(b_row[0]).get("content") or {}
                                    p_c = json.loads(p_row[0]).get("content") or {}
                                    supi = str(b_c.get("supi") or "")
                                    slot = "ue1" if supi.endswith("0001") else ("ue2" if supi.endswith("0002") else None)
                                    gbr_k = float(p_c.get("gbr_kbps") or 0.0)
                                    mbr_k = float(p_c.get("mbr_kbps") or 0.0)
                                    allocs.append({
                                        "service_id": sid,
                                        "user_slot": slot,
                                        "supi": supi,
                                        "committed_mbps": round(gbr_k / 1000.0, 3),
                                        "mbr_mbps": round(mbr_k / 1000.0, 3),
                                        "class_id": (p_c.get("class") or {}).get("class_id"),
                                    })
                        data["_resident_allocations"] = allocs
                except Exception:
                    pass
        out[fid] = {"ok": True, "data": data}
    except Exception as exc:
        out[fid] = {"ok": False, "error": str(exc)}
sys.stdout.write(json.dumps(out, ensure_ascii=False))
"""


def _parse_iso(value: str | None, fallback: datetime) -> datetime:
    if not value:
        return fallback
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def fetch_dashboard_state(url: str = DEFAULT_DASHBOARD_URL, timeout: float = 5.0) -> dict[str, Any]:
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(url, timeout=timeout) as response:
        return json.load(response)


def fetch_remote_loopback_batch(
    ssh_alias: str,
    urls: dict[str, str],
    timeout: float = 15.0,
) -> dict[str, dict[str, Any]]:
    """Probe multiple loopback HTTP endpoints on one VM in a single SSH call."""
    payload_json = json.dumps({'timeout': timeout, 'urls': urls}, ensure_ascii=False)
    script = _REMOTE_BATCH_TEMPLATE.replace('__PAYLOAD_LITERAL__', json.dumps(payload_json))
    kwargs = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
    completed = subprocess.run(
        [
            'ssh',
            '-T',
            '-o', 'BatchMode=yes',
            '-o', 'ConnectTimeout=25',
            '-o', 'ServerAliveInterval=10',
            '-o', 'ServerAliveCountMax=3',
            ssh_alias,
            'python3', '-',
        ],
        input=script,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=max(65.0, timeout * max(1, len(urls)) + 25.0),
        **kwargs,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or 'ssh error').strip().splitlines()[-1]
        return {fid: {'ok': False, 'error': f'SSH {ssh_alias} failed: {detail}'} for fid in urls}
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        return {fid: {'ok': False, 'error': f'Invalid JSON from {ssh_alias}: {exc}'} for fid in urls}


def _extract_instance_item(function_id: str, payload: dict[str, Any], fallback_at: datetime) -> InstanceItem:
    """Normalize the /healthz response of each of the four R3 instances."""
    raw = payload.get('instance') if isinstance(payload.get('instance'), dict) else payload
    observed_at = _parse_iso(raw.get('observed_at'), fallback_at)
    runtime_raw = raw.get('runtime_bindings')
    node_raw = raw.get('node_bindings')
    evidence_raw = raw.get('evidence_refs') or ()
    return InstanceItem(
        instance_id=str(raw['instance_id']),
        function_id=str(raw.get('function_id') or function_id),
        implementation_ref=raw.get('implementation_ref'),
        configuration_ref=raw.get('configuration_ref'),
        runtime_bindings=tuple(runtime_raw) if isinstance(runtime_raw, list) else None,
        node_bindings=tuple(node_raw) if isinstance(node_raw, list) else None,
        state=raw.get('state', 'unknown'),
        observed_at=observed_at,
        evidence_refs=tuple(str(e) for e in evidence_raw),
    )


class ClusterPerceptor:
    """Read-only aggregator producing r3-observation-v1 and live-bound catalog."""

    def __init__(
        self,
        *,
        endpoints: dict[str, dict[str, Any]] | None = None,
        dashboard_url: str = DEFAULT_DASHBOARD_URL,
        dashboard_fetcher: DashboardFetcher = fetch_dashboard_state,
        remote_fetcher: RemoteHttpFetcher | None = None,
        remote_batch_fetcher: RemoteBatchFetcher = fetch_remote_loopback_batch,
        ttl_seconds: int = 120,
        now_fn: Callable[[], datetime] | None = None,
    ):
        self.endpoints = endpoints or R3_INSTANCE_ENDPOINTS
        self.dashboard_url = dashboard_url
        self.dashboard_fetcher = dashboard_fetcher
        self.remote_fetcher = remote_fetcher
        self.remote_batch_fetcher = remote_batch_fetcher
        self.ttl_seconds = ttl_seconds
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    def _collect_nodes(self, fallback_at: datetime) -> tuple[ObservationCollection, datetime | None]:
        try:
            state = self.dashboard_fetcher(self.dashboard_url, 5.0)
        except Exception as error:
            return (
                ObservationCollection(
                    status='unavailable',
                    scope={'cluster_ref': CLUSTER_REF, 'node_names': list(NODE_LOCATIONS)},
                    items=(),
                    evidence_refs=(),
                    issues=(f'dashboard_unavailable: {error}',),
                ),
                None,
            )

        if state.get('error') or state.get('source') not in ('ssh', 'local') or not state.get('data'):
            return (
                ObservationCollection(
                    status='unavailable',
                    scope={'cluster_ref': CLUSTER_REF, 'node_names': list(NODE_LOCATIONS)},
                    items=(),
                    evidence_refs=(),
                    issues=(f"dashboard_invalid_source: {state.get('error') or state.get('source')}",),
                ),
                None,
            )

        data = state['data']
        observed_at = _parse_iso(data.get('observedAt'), fallback_at)
        raw_nodes = data.get('nodes') or []
        items: list[NodeItem] = []
        for node in raw_nodes:
            name = str(node['name'])
            pressure_flag = node.get('pressure')
            pressure = (
                NodePressure(memory=bool(pressure_flag), disk=bool(pressure_flag), pid=bool(pressure_flag))
                if isinstance(pressure_flag, bool)
                else None
            )
            items.append(
                NodeItem(
                    name=name,
                    uid=node.get('uid'),
                    ready=node.get('ready') if isinstance(node.get('ready'), bool) else None,
                    pressure=pressure,
                    unschedulable=node.get('unschedulable') if isinstance(node.get('unschedulable'), bool) else None,
                    taints=tuple(node['taints']) if isinstance(node.get('taints'), list) else None,
                    locations=NODE_LOCATIONS.get(name),
                    observed_at=observed_at,
                    evidence_refs=(make_ref('dashboard-state', {'observedAt': data.get('observedAt'), 'node': name}),),
                )
            )

        expected = set(NODE_LOCATIONS)
        found = {item.name for item in items}
        issues: list[str] = []
        if expected - found:
            issues.append(f'missing_nodes: {sorted(expected - found)}')
        status = 'complete' if not issues and len(items) == len(expected) else ('partial' if items else 'unavailable')
        return (
            ObservationCollection(
                status=status,
                scope={'cluster_ref': CLUSTER_REF, 'node_names': sorted(expected)},
                items=tuple(items),
                evidence_refs=(make_ref('dashboard-snapshot', {'observedAt': data.get('observedAt')}),),
                issues=tuple(issues),
            ),
            observed_at,
        )

    def _fetch_all_instances(self) -> dict[str, dict[str, Any]]:
        if self.remote_fetcher is not None:
            results: dict[str, dict[str, Any]] = {}
            for fid, meta in self.endpoints.items():
                url = meta['control_url'].rstrip('/') + meta.get('health_path', '/healthz')
                try:
                    results[fid] = {'ok': True, 'data': self.remote_fetcher(meta['ssh_alias'], url, 6.0)}
                except Exception as exc:
                    results[fid] = {'ok': False, 'error': str(exc)}
            return results

        grouped: dict[str, dict[str, str]] = {}
        for fid, meta in self.endpoints.items():
            alias = meta['ssh_alias']
            url = meta['control_url'].rstrip('/') + meta.get('health_path', '/healthz')
            grouped.setdefault(alias, {})[fid] = url

        results = {}
        with ThreadPoolExecutor(max_workers=max(1, len(grouped))) as pool:
            futures = {
                pool.submit(self.remote_batch_fetcher, alias, urls, 15.0): (alias, urls)
                for alias, urls in grouped.items()
            }
            for future, (alias, urls) in futures.items():
                try:
                    batch = future.result()
                except Exception as exc:
                    batch = {fid: {'ok': False, 'error': f'SSH {alias} failed: {exc}'} for fid in urls}
                results.update(batch)
        return results

    def _collect_instances(
        self, fallback_at: datetime
    ) -> tuple[ObservationCollection, dict[str, dict[str, Any]], dict[str, Any], list[datetime]]:
        items: list[InstanceItem] = []
        evidence_refs: list[str] = []
        issues: list[str] = []
        profiles: dict[str, dict[str, Any]] = {}
        backend_records: dict[str, Any] = {}
        timestamps: list[datetime] = []

        raw_results = self._fetch_all_instances()
        for function_id in self.endpoints:
            entry = raw_results.get(function_id) or {'ok': False, 'error': 'missing_probe_result'}
            if not entry.get('ok'):
                issues.append(f"{function_id}_unreachable: {entry.get('error')}")
                continue
            try:
                payload = entry['data']
                item = _extract_instance_item(function_id, payload, fallback_at)
                items.append(item)
                evidence_refs.extend(item.evidence_refs)
                timestamps.append(item.observed_at)
                profiles[function_id] = {
                    'implementation_ref': item.implementation_ref,
                    'configuration_ref': item.configuration_ref,
                    'raw_health': payload,
                }
                if isinstance(payload.get('backend_ref'), str) and isinstance(payload.get('backend'), dict):
                    backend_records[payload['backend_ref']] = payload['backend']
            except Exception as error:
                issues.append(f'{function_id}_parse_error: {error}')

        if len(items) == len(self.endpoints):
            status = 'complete'
        elif items:
            status = 'partial'
        else:
            status = 'unavailable'

        collection = ObservationCollection(
            status=status,
            scope={'cluster_ref': CLUSTER_REF, 'function_ids': list(self.endpoints)},
            items=tuple(items),
            evidence_refs=tuple(dict.fromkeys(evidence_refs)),
            issues=tuple(issues),
        )
        return collection, profiles, backend_records, timestamps

    def _collect_capacity(
        self, profiles: dict[str, dict[str, Any]], fallback_at: datetime
    ) -> ObservationCollection:
        assure_info = profiles.get('native-assurance') or {}
        raw = assure_info.get('raw_health') or {}
        backend_ref = raw.get('backend_ref')
        generation_ref = raw.get('generation_ref')
        if not isinstance(backend_ref, str):
            return ObservationCollection(
                status='unavailable',
                scope={'cluster_ref': CLUSTER_REF, 'pool_refs': ['r3-native-qos-dl-root']},
                items=(),
                evidence_refs=(),
                issues=('native_assurance_backend_unavailable',),
            )

        observed_at = _parse_iso((raw.get('instance') or {}).get('observed_at'), fallback_at)
        resident_allocs = raw.get('_resident_allocations')
        has_live_allocs = isinstance(resident_allocs, list)
        committed_mbps = (
            round(min(10.0, sum(float(a.get('committed_mbps') or 0.0) for a in resident_allocs)), 3)
            if has_live_allocs
            else None
        )
        headroom_mbps = round(10.0 - committed_mbps, 3) if committed_mbps is not None else None
        pool = CapacityItem(
            pool_ref='r3-native-qos-dl-root',
            ref=make_ref('cap-pool', {'backend_ref': backend_ref, 'generation_ref': generation_ref}),
            owner={'type': 'native_backend', 'backend_ref': backend_ref, 'generation_ref': generation_ref},
            resource='qos_bandwidth',
            unit='Mbps',
            direction='downlink',
            accounting_contract_ref='r3-oai-qos-development-v1',
            accounting_contract={
                'shared_root_capacity_mbps': 10.0,
                'deduplication': 'direct_pdu_parent_classes_only',
            },
            limit=10.0,
            committed=committed_mbps,
            headroom=headroom_mbps,
            allocations=tuple(resident_allocs) if has_live_allocs else (),
            observed_at=observed_at,
            evidence_refs=tuple((raw.get('instance') or {}).get('evidence_refs') or ()),
        )
        return ObservationCollection(
            status='complete' if has_live_allocs else 'partial',
            scope={'cluster_ref': CLUSTER_REF, 'pool_refs': ['r3-native-qos-dl-root']},
            items=(pool,),
            evidence_refs=pool.evidence_refs,
            issues=() if has_live_allocs else ('live_committed_bandwidth_requires_per_binding_state_query',),
        )

    def observe(self) -> tuple[ObservationSnapshot, FunctionCatalog]:
        now_at = self.now_fn()
        nodes_col, nodes_at = self._collect_nodes(now_at)
        instances_col, profiles, backend_records, inst_times = self._collect_instances(now_at)
        capacity_col = self._collect_capacity(profiles, now_at)

        all_times = [t for t in [nodes_at, *inst_times] if t is not None]
        observed_at = min(all_times) if all_times else now_at
        expires_at = observed_at + timedelta(seconds=self.ttl_seconds)

        ue_sessions_col = ObservationCollection(
            status='unavailable',
            scope={'cluster_ref': CLUSTER_REF, 'user_slots': ['ue1', 'ue2']},
            items=(),
            evidence_refs=(),
            issues=('ue_session_collector_not_bound_in_m1_readonly_probe',),
        )
        service_bindings_col = ObservationCollection(
            status='unavailable',
            scope={'cluster_ref': CLUSTER_REF, 'service_ids': []},
            items=(),
            evidence_refs=(),
            issues=('service_bindings_store_empty_before_m3_execution',),
            flow_records={},
        )
        policies_col = ObservationCollection(
            status='partial' if backend_records else 'unavailable',
            scope={'cluster_ref': CLUSTER_REF, 'backend_refs': sorted(backend_records), 'kinds': ['route', 'native_qos']},
            items=(),
            evidence_refs=(),
            issues=('active_policy_enumeration_requires_binding_refs',),
            backend_records=backend_records,
        )

        top_issues = tuple(
            dict.fromkeys(
                [
                    *nodes_col.issues,
                    *instances_col.issues,
                    *capacity_col.issues,
                ]
            )
        )

        snapshot_body = {
            'mode': 'observed',
            'observed_at': observed_at.isoformat(),
            'nodes': [n.model_dump(mode='json') for n in nodes_col.items],
            'instances': [i.model_dump(mode='json') for i in instances_col.items],
        }
        snapshot = ObservationSnapshot(
            ref=make_ref('r3-obs', snapshot_body),
            mode='observed',
            observed_at=observed_at,
            expires_at=expires_at,
            nodes=nodes_col,
            instances=instances_col,
            ue_sessions=ue_sessions_col,
            service_bindings=service_bindings_col,
            policies=policies_col,
            capacity=capacity_col,
            issues=top_issues,
        )
        catalog = build_r3_catalog(profiles)
        return snapshot, catalog


class FixturePerceptor:
    """Load an explicitly labelled offline fixture; never redate it as live."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.snapshot = ObservationSnapshot.model_validate_json(self.path.read_text(encoding='utf-8-sig'))
        if self.snapshot.mode != 'fixture':
            raise ValueError('Offline observation fixture must have mode="fixture"')

    def observe(self) -> tuple[ObservationSnapshot, FunctionCatalog]:
        return self.snapshot, build_r3_catalog()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Read-only R3 cluster & 4-instance perception probe (M1).')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--live', action='store_true', help='Probe live dashboard and four R3 instances via SSH')
    group.add_argument('--fixture', type=Path, help='Load an offline mode=fixture observation JSON')
    args = parser.parse_args(argv)

    if args.live:
        snapshot, catalog = ClusterPerceptor().observe()
    else:
        snapshot, catalog = FixturePerceptor(args.fixture).observe()

    summary = {
        'observation_ref': snapshot.ref,
        'mode': snapshot.mode,
        'observed_at': snapshot.observed_at.isoformat(),
        'expires_at': snapshot.expires_at.isoformat(),
        'nodes_status': snapshot.nodes.status,
        'nodes_count': len(snapshot.nodes.items),
        'instances_status': snapshot.instances.status,
        'instances': [
            {'function_id': i.function_id, 'instance_id': i.instance_id, 'state': i.state}
            for i in snapshot.instances.items
        ],
        'capacity_status': snapshot.capacity.status,
        'catalog_ref': catalog.ref,
        'issues': list(snapshot.issues),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
