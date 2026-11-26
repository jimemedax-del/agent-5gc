"""Offline unit tests for R3 Agent orchestrator M1 (v1 contracts, catalog, perception)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from services.cnf_agent.orchestrator import (
    BandwidthTarget,
    BusinessIntent,
    CapabilityEntry,
    ChainStepDraft,
    ClusterPerceptor,
    FixturePerceptor,
    FunctionCatalog,
    FunctionCatalogEntry,
    ObservationCollection,
    ObservationSnapshot,
    SourceRef,
    ValidationResult,
    build_r3_catalog,
)


def _sample_dashboard_state(observed_at: str) -> dict:
    return {
        'source': 'ssh',
        'error': None,
        'data': {
            'observedAt': observed_at,
            'nodes': [
                {'name': 'lhm-virtual-machine', 'uid': 'uid-vm1', 'ready': True, 'pressure': False},
                {'name': 'worker-upf', 'uid': 'uid-vm2', 'ready': True, 'pressure': False},
                {'name': 'ran-test', 'uid': 'uid-vm3', 'ready': True, 'pressure': False},
            ],
            'pods': [{'name': 'p1', 'ready': True}],
        },
    }


def _sample_remote_responses(ts: str) -> dict[tuple[str, str], dict]:
    return {
        ('free5gc-vm-1', 'http://127.0.0.1:8775/healthz'): {
            'instance_id': 'r3-identify-03',
            'function_id': 'traffic-identification',
            'implementation_ref': 'impl-identify-03',
            'configuration_ref': 'cfg-identify-03',
            'runtime_bindings': [{'type': 'host_worker', 'worker_ref': 'w-id'}],
            'node_bindings': None,
            'state': 'ready',
            'observed_at': ts,
            'evidence_refs': ['ev-id-1'],
        },
        ('free5gc-vm-1', 'http://127.0.0.1:8777/healthz'): {
            'instance': {
                'instance_id': 'r3-steer-01',
                'function_id': 'business-steering',
                'implementation_ref': 'impl-steer-01',
                'configuration_ref': None,
                'runtime_bindings': [{'type': 'host_worker', 'worker_ref': 'w-st'}],
                'node_bindings': None,
                'state': 'ready',
                'observed_at': ts,
                'evidence_refs': ['ev-st-1'],
            },
            'backend_ref': 'backend-steer-01',
            'generation_ref': 'gen-steer-01',
        },
        ('free5gc-vm-3', 'http://127.0.0.1:8781/healthz'): {
            'instance': {
                'instance_id': 'r3-video-03',
                'function_id': 'edge-video-processing',
                'implementation_ref': 'impl-video-03',
                'configuration_ref': 'cfg-video-03',
                'runtime_bindings': [{'type': 'host_worker', 'worker_ref': 'w-vd'}],
                'node_bindings': [{'name': 'ran-test', 'uid': 'uid-vm3'}],
                'state': 'ready',
                'observed_at': ts,
                'evidence_refs': ['ev-vd-1'],
            },
            'generation_ref': 'gen-video-03',
        },
        ('free5gc-vm-1', 'http://127.0.0.1:8783/healthz'): {
            'instance': {
                'instance_id': 'r3-assure-01',
                'function_id': 'native-assurance',
                'implementation_ref': 'impl-assure-01',
                'configuration_ref': 'cfg-assure-01',
                'runtime_bindings': [{'type': 'host_worker', 'worker_ref': 'w-as'}],
                'node_bindings': None,
                'state': 'ready',
                'observed_at': ts,
                'evidence_refs': ['ev-as-1'],
            },
            'backend_ref': 'backend-assure-01',
            'backend': {'runtime_bindings': [], 'generation_ref': 'gen-as-01'},
            'generation_ref': 'gen-as-01',
        },
    }


class TestOrchestratorM1Contracts(unittest.TestCase):
    def test_bandwidth_bounds_and_extra_forbid(self):
        bw = BandwidthTarget(direction='downlink', min_mbps=2.0, max_mbps=6.0)
        self.assertEqual(bw.min_mbps, 2.0)

        with self.assertRaises(ValidationError):
            BandwidthTarget(direction='downlink', min_mbps=8.0, max_mbps=4.0)
        with self.assertRaises(ValidationError):
            BandwidthTarget(direction='downlink')
        with self.assertRaises(ValidationError):
            BandwidthTarget(direction='downlink', min_mbps=2.0, unknown_field=1)  # type: ignore[call-arg]

    def test_source_ref_and_intent_pointers(self):
        src = SourceRef(kind='user_message', ref='m1', quote='给UE1视频保障6Mbps')
        intent = BusinessIntent(
            service_id='svc-video-1',
            user_slot='ue1',
            business='video',
            bandwidth_targets=(BandwidthTarget(direction='downlink', min_mbps=6.0),),
            sources={'/user_slot': (src,)},
        )
        self.assertEqual(intent.user_slot, 'ue1')

        with self.assertRaises(ValidationError):
            SourceRef(kind='user_message', ref='m1', quote='   ')
        with self.assertRaises(ValidationError):
            BusinessIntent(sources={'user_slot': (src,)})

    def test_deferred_step_and_validation_qualification_rules(self):
        with self.assertRaises(ValidationError):
            ChainStepDraft(key='s1', function_id='native-assurance', activation='deferred', issue_keys=())

        now = datetime(2026, 11, 26, 4, 0, tzinfo=timezone.utc)
        with self.assertRaises(ValidationError):
            ValidationResult(
                ref='vr-1',
                validation_input_ref='vi-1',
                proposal_ref='p-1',
                model_input_ref='mi-1',
                intent_keys=('k1',),
                validator_ref='val-1',
                status='rejected',
                checked_at=now,
                expires_at=now + timedelta(seconds=60),
                preparation_intent_keys=('k1',),
            )

    def test_catalog_acyclic_check(self):
        f1 = FunctionCatalogEntry(id='f-id', kind='identify', requires=('steer',), allowed_nodes=('vm1',))
        f2 = FunctionCatalogEntry(id='f-st', kind='steer', requires=('identify',), allowed_nodes=('vm1',))
        f3 = FunctionCatalogEntry(id='f-vd', kind='video_process', requires=('steer',), allowed_nodes=('vm3',))
        f4 = FunctionCatalogEntry(id='f-as', kind='assure', requires=('steer',), allowed_nodes=('vm1',))
        with self.assertRaises(ValidationError):
            FunctionCatalog(ref='bad-cat', functions=(f1, f2, f3, f4))

    def test_verified_capability_requires_evidence_and_contract(self):
        with self.assertRaises(ValidationError):
            CapabilityEntry(id='cap1', support_status='verified_supported', contract_ref=None, evidence_refs=())


class TestOrchestratorM1Catalog(unittest.TestCase):
    def test_build_r3_catalog_boundaries(self):
        catalog = build_r3_catalog()
        self.assertEqual(catalog.version, 'r3-function-catalog-v1')
        self.assertEqual({f.kind for f in catalog.functions}, {'identify', 'steer', 'video_process', 'assure'})

        assure = next(f for f in catalog.functions if f.kind == 'assure')
        caps = {c.id: c.support_status for c in assure.capabilities}
        self.assertEqual(caps['downlink_bandwidth_native_qos'], 'verified_supported')
        self.assertEqual(caps['uplink_bandwidth_native_qos'], 'unsupported')
        self.assertEqual(caps['strict_latency_sla'], 'unverified')
        self.assertEqual(caps['packet_loss_sla'], 'unverified')


class TestOrchestratorM1Perception(unittest.TestCase):
    def test_cluster_perceptor_complete_snapshot(self):
        ts = '2026-11-26T04:00:00+00:00'
        remote_map = _sample_remote_responses(ts)

        perceptor = ClusterPerceptor(
            dashboard_fetcher=lambda url, timeout: _sample_dashboard_state('2026-11-26T03:59:50+00:00'),
            remote_fetcher=lambda alias, url, timeout: remote_map[(alias, url)],
            now_fn=lambda: datetime(2026, 11, 26, 4, 0, 5, tzinfo=timezone.utc),
        )
        snapshot, catalog = perceptor.observe()

        self.assertEqual(snapshot.mode, 'observed')
        self.assertEqual(snapshot.nodes.status, 'complete')
        self.assertEqual(len(snapshot.nodes.items), 3)
        self.assertEqual(snapshot.instances.status, 'complete')
        self.assertEqual(len(snapshot.instances.items), 4)
        # Conservative observed_at picks the earliest timestamp across sources.
        self.assertEqual(snapshot.observed_at, datetime(2026, 11, 26, 3, 59, 50, tzinfo=timezone.utc))
        self.assertEqual(snapshot.capacity.status, 'partial')
        self.assertEqual(snapshot.capacity.items[0].limit, 10.0)
        self.assertIsNone(snapshot.capacity.items[0].committed)

        # Live implementation_ref propagates into catalog.
        video_entry = next(f for f in catalog.functions if f.kind == 'video_process')
        self.assertEqual(video_entry.implementation_ref, 'impl-video-03')

    def test_cluster_perceptor_partial_and_unavailable(self):
        ts = '2026-11-26T04:00:00+00:00'
        remote_map = _sample_remote_responses(ts)
        del remote_map[('free5gc-vm-3', 'http://127.0.0.1:8781/healthz')]

        def _failing_dashboard(url: str, timeout: float):
            raise ConnectionRefusedError('dashboard offline')

        def _partial_remote(alias: str, url: str, timeout: float):
            if (alias, url) not in remote_map:
                raise RuntimeError('vm3 unreachable')
            return remote_map[(alias, url)]

        perceptor = ClusterPerceptor(
            dashboard_fetcher=_failing_dashboard,
            remote_fetcher=_partial_remote,
            now_fn=lambda: datetime(2026, 11, 26, 4, 0, 5, tzinfo=timezone.utc),
        )
        snapshot, _ = perceptor.observe()

        self.assertEqual(snapshot.nodes.status, 'unavailable')
        self.assertEqual(snapshot.nodes.items, ())
        self.assertEqual(snapshot.instances.status, 'partial')
        self.assertEqual(len(snapshot.instances.items), 3)
        self.assertTrue(any('edge-video-processing_unreachable' in issue for issue in snapshot.issues))

    def test_fixture_perceptor_rejects_observed_mode(self):
        ts = datetime(2026, 11, 26, 4, 0, tzinfo=timezone.utc)
        empty_col = ObservationCollection(status='unavailable', items=())
        snap = ObservationSnapshot(
            ref='obs-1',
            mode='observed',
            observed_at=ts,
            expires_at=ts + timedelta(seconds=60),
            nodes=empty_col,
            instances=empty_col,
            ue_sessions=empty_col,
            service_bindings=empty_col,
            policies=empty_col,
            capacity=empty_col,
        )
        with TemporaryDirectory() as tmp:
            bad_path = Path(tmp) / 'obs.json'
            bad_path.write_text(snap.model_dump_json(), encoding='utf-8')
            with self.assertRaises(ValueError):
                FixturePerceptor(bad_path)

            good_snap = snap.model_copy(update={'mode': 'fixture'})
            good_path = Path(tmp) / 'fixture.json'
            good_path.write_text(good_snap.model_dump_json(), encoding='utf-8')
            loaded, catalog = FixturePerceptor(good_path).observe()
            self.assertEqual(loaded.mode, 'fixture')
            self.assertEqual(catalog.version, 'r3-function-catalog-v1')


if __name__ == '__main__':
    unittest.main()
