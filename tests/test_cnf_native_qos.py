"""Native QoS preparation must not promote observations to guarantee evidence."""
import copy
from datetime import datetime, timedelta, timezone
import unittest

from services.cnf_agent.legacy.native_qos import digest, marker_source, preflight, restore_comparison, validate_inventory, snapshot_evidence

NOW = datetime(2026, 11, 19, 14, tzinfo=timezone.utc)


def inventory():
    host = {'kernel': '6.8.0', 'btfAvailable': True, 'bpfKernelOptions': {'CONFIG_BPF': 'y'}, 'bpftoolVersion': {'ok': True}}
    upf = {'pod': {'node': 'worker-upf', 'containers': [{'imageID': 'sha256:original', 'restartCount': 0}]},
           'nativeSwitch': {'ok': True, 'stdout': 'QoS Enable: 0'}}
    report = {'version': 'r3-native-qos-inventory-v1', 'mode': 'observed', 'captureId': 'first',
        'upfHost': {'host': host}, 'cluster': {'observedAt': NOW.isoformat(), 'cluster': {
            'clusterUid': 'test-cluster', 'nodes': [{'name': n, 'uid': n, 'ready': True, 'pressure': []}
                for n in ('lhm-virtual-machine', 'worker-upf', 'ran-test')],
            'pods': [{'ready': True, 'terminating': False}],
            'configuration': [{'kind': 'Deployment', 'namespace': 'free5gc', 'name': 'upf', 'uid': 'original', 'bodyHash': 'abc'}],
            'maintenanceWindow': False, 'sessions': {s: {'registered': True, 'active': True, 'addresses': ['10.60.0.' + str(i)], 'idle': True}
                for i, s in enumerate(('ue1', 'ue2'), 3)}, 'upf': upf}}}
    return signed(report)


def signed(report):
    report['ref'] = digest({k: v for k, v in report.items() if k != 'ref'})
    return report


class NativeQosTests(unittest.TestCase):
    def test_operator_confirmation_preserves_unknown_snapshot_names(self):
        nodes = ['lhm-virtual-machine', 'worker-upf', 'ran-test']
        value = {'version': 'r3-snapshot-confirmation-v1', 'source': 'user_confirmation',
            'statement': '现在快照已经全部完成，继续吧', 'reportedAt': NOW.isoformat(),
            'coveredNodes': nodes, 'references': {name: None for name in nodes}}
        result = snapshot_evidence(value)
        self.assertFalse(result['hypervisorVerified'])
        self.assertTrue(all(v is None for v in result['references'].values()))
        for change in ('missing_node', 'no_statement', 'unknown_source'):
            wrong = copy.deepcopy(value)
            if change == 'missing_node': wrong['coveredNodes'].pop()
            elif change == 'no_statement': wrong['statement'] = ''
            else: wrong['source'] = 'model_inference'
            with self.assertRaises(ValueError): snapshot_evidence(wrong)

    def test_healthy_bpf_host_does_not_pass_native_qos_gates(self):
        result = preflight(inventory(), NOW)
        self.assertTrue(result['readyForSnapshotDrill'])
        self.assertFalse(result['readyForUpfSwap'])
        self.assertEqual(result['gate1'], 'not_tested')
        self.assertEqual(result['gate2'], 'not_tested')
        self.assertFalse(result['nativeGuaranteeVerified'])

    def test_unavailable_container_queries_are_not_treated_as_idle_or_false_sessions(self):
        value = inventory()
        value['cluster']['cluster']['sessions']['ue1'].update(queryStatus='unavailable', registered=None,
            active=None, addresses=None, idle=None, errors={'registration': 'kubelet proxy 502'})
        result = preflight(signed(value), NOW)
        self.assertFalse(result['checks']['sessionQueriesAvailable'])
        self.assertFalse(result['checks']['sessionsActive'])
        self.assertFalse(result['checks']['trafficIdle'])
        self.assertFalse(result['readyForSnapshotDrill'])

    def test_tampered_capture_and_foreign_cluster_rejected(self):
        value = inventory(); value['mode'] = 'simulated'
        with self.assertRaises(ValueError): validate_inventory(value)
        value = inventory(); value['cluster']['cluster']['clusterUid'] = 'tampered'
        with self.assertRaises(ValueError): validate_inventory(value)
        value = inventory(); value['cluster']['cluster']['nodes'][0]['name'] = 'cloud'
        with self.assertRaises(ValueError): validate_inventory(signed(value))

    def test_active_flow_unregistered_session_or_maintenance_blocks_drill(self):
        for path, changed in [('idle', False), ('registered', False), ('active', False), ('addresses', [])]:
            value = inventory(); value['cluster']['cluster']['sessions']['ue1'][path] = changed
            self.assertFalse(preflight(signed(value), NOW)['readyForSnapshotDrill'])
        value = inventory(); value['cluster']['cluster']['maintenanceWindow'] = True
        self.assertFalse(preflight(signed(value), NOW)['readyForSnapshotDrill'])

    def test_native_switch_upf_placement_and_stale_capture_are_checked(self):
        value = inventory(); value['cluster']['cluster']['upf']['nativeSwitch']['stdout'] = 'QoS Enable: 1'
        self.assertFalse(preflight(signed(value), NOW)['readyForSnapshotDrill'])
        value = inventory(); value['cluster']['cluster']['upf']['pod']['node'] = 'ran-test'
        self.assertFalse(preflight(signed(value), NOW)['readyForSnapshotDrill'])
        self.assertFalse(preflight(inventory(), NOW + timedelta(seconds=121))['readyForSnapshotDrill'])
        self.assertFalse(preflight(inventory(), NOW - timedelta(seconds=1))['readyForSnapshotDrill'])

    def test_restore_comparison_cannot_substitute_for_business_or_snapshot_test(self):
        from unittest.mock import patch
        with patch('services.cnf_agent.legacy.native_qos.dt') as clock:
            clock.datetime.now.return_value = NOW
            clock.datetime.fromisoformat.side_effect = datetime.fromisoformat
            result = restore_comparison(inventory(), inventory())
        self.assertTrue(result['configurationRestored'])
        self.assertFalse(result['snapshotDrillPassed'])
        self.assertTrue(result['businessRegressionRequired'])

    def test_configuration_image_kernel_or_guard_drift_cannot_be_restored(self):
        for field in ('configuration', 'image', 'kernel', 'guard', 'clusterUid'):
            value = inventory()
            if field == 'configuration': value['cluster']['cluster']['configuration'][0]['bodyHash'] = 'changed'
            elif field == 'image': value['cluster']['cluster']['upf']['pod']['containers'][0]['imageID'] = 'other'
            elif field == 'kernel': value['upfHost']['host']['kernel'] = 'other'
            elif field == 'guard': value['cluster']['cluster']['maintenanceWindow'] = True
            else: value['cluster']['cluster']['clusterUid'] = 'other'
            result = restore_comparison(inventory(), signed(value))
            self.assertFalse(result['configurationRestored'])

    def test_marker_probe_cannot_delete_or_inject_arbitrary_resources(self):
        for marker in ('../bad', 'a' * 31, 'x' * 32, "'; shell"):
            with self.assertRaises(ValueError): marker_source('create', marker)
        for action in ('delete', 'swap', 'apply'):
            with self.assertRaises(ValueError): marker_source(action, 'a' * 32)
        for action in ('read', 'create'):
            source = marker_source(action, 'a' * 32)
            compile(source, '<restore-marker>', 'exec')
            self.assertNotIn("['delete'", source)
            self.assertIn('LOCK_EX|fcntl.LOCK_NB', source)
            self.assertIn('pass_fds=(fd,)', source)

    def test_core_adapter_refuses_guard_even_if_holder_process_has_exited(self):
        import importlib.util
        import os
        from pathlib import Path
        import tempfile
        from unittest.mock import Mock, patch
        spec = importlib.util.spec_from_file_location('qos_guard_core', Path(__file__).resolve().parents[1] / 'scripts/cnf-core-state.py')
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as folder:
            guard = Path(folder) / '.work/cnf-native-qos/window.json'
            guard.parent.mkdir(parents=True)
            guard.write_text('{"marker":"owned"}')
            fake = Mock(LOCK_EX=1, LOCK_NB=2)
            backend = module.Backend()
            with patch.dict('sys.modules', {'fcntl': fake}), patch.object(module.Path, 'home', return_value=Path(folder)), patch.object(module.os, 'O_NOFOLLOW', 0, create=True):
                with self.assertRaisesRegex(RuntimeError, 'QoS snapshot/restore window'):
                    backend.__enter__()
            with self.assertRaises(OSError): os.fstat(backend.descriptor)


if __name__ == '__main__':
    unittest.main()
