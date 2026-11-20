"""Fixed-state adoption and snapshot validation must reject drift before mutation."""
import copy
import importlib.util
from pathlib import Path
import unittest

module = importlib.util.spec_from_file_location('cnf_profile', Path(__file__).resolve().parents[1] / 'scripts/cnf-profile.py')
p = importlib.util.module_from_spec(module)
module.loader.exec_module(p)


class FixedProfileTests(unittest.TestCase):
    def objects(self, state):
        return {(d['kind'], d['metadata']['name']): copy.deepcopy(d) for d in p.render(state)}

    def test_four_states_have_unique_recognition(self):
        for state in p.profile()['states']:
            self.assertEqual(p.detect(self.objects(state)), state)

    def test_current_manifests_omit_unused_m1_config(self):
        for state in p.profile()['states']:
            self.assertNotIn(('ConfigMap', 'cnf-m1-envoy'), self.objects(state))
            self.assertIn(('ConfigMap', 'cnf-m2-envoy'), self.objects(state))

    def test_exact_legacy_configuration_is_still_recognized(self):
        for state in p.profile()['states']:
            objects = {(d['kind'], d['metadata']['name']): copy.deepcopy(d)
                       for d in p.render(state, include_legacy_config=True)}
            self.assertEqual(p.detect(objects), state)
            objects['ConfigMap', 'cnf-m1-envoy']['data']['envoy.yaml'] += '\n# changed\n'
            with self.assertRaises(RuntimeError):
                p.detect(objects)

    def test_frozen_legacy_snapshot_hashes_are_supported(self):
        hashes = {
            'neutral': '8801745b78a0d04e206806f5016dd6467179342fe261ccee7a7e1cb049dab6f2',
            'qos': '6b3b1360c9ae7cd0fa652ee465d8c345d8547c53ca9b1cf4ae7cf7c1d5bbf331',
            'placed': '481938e0b6fe44af99b079bbb735ea60371bb914bfa6fada45528bd07aafe067',
            'protected': '23d19000ddc7dbd1f4b5934f9e0140a08ff604ecebab98eb069b84bad1d63a2b',
        }
        for state, expected in hashes.items():
            self.assertEqual(p.digest(p.render(state, include_legacy_config=True)), expected)
            snapshot = p.snapshot(state, {})
            snapshot['manifestSha256'] = expected
            self.assertEqual(p.validate_snapshot(snapshot), state)

    def test_additional_allow_policy_is_not_adopted(self):
        objects = self.objects('protected')
        objects['NetworkPolicy', 'allow-all'] = {'kind': 'NetworkPolicy'}
        with self.assertRaisesRegex(RuntimeError, 'refuse to overwrite'):
            p.detect(objects)

    def test_modified_node_selector_is_not_adopted(self):
        objects = self.objects('protected')
        objects['Deployment', 'cnf-m2-edge']['spec']['template']['spec']['nodeSelector'] = {'kubernetes.io/hostname': 'other'}
        with self.assertRaises(RuntimeError):
            p.detect(objects)

    def test_unexpected_environment_is_not_adopted(self):
        objects = self.objects('protected')
        objects['Deployment', 'cnf-m1-backend']['spec']['template']['spec']['containers'][0]['env'] = [{'name': 'EXTRA', 'value': 'x'}]
        with self.assertRaises(RuntimeError):
            p.detect(objects)

    def test_additional_capability_is_not_adopted(self):
        objects = self.objects('protected')
        objects['Deployment', 'cnf-m1-backend']['spec']['template']['spec']['containers'][0]['securityContext']['capabilities']['add'] = ['NET_ADMIN']
        with self.assertRaises(RuntimeError):
            p.detect(objects)

    def test_valid_fixed_snapshot(self):
        self.assertEqual(p.validate_snapshot(p.snapshot('protected', {})), 'protected')

    def test_snapshot_state_edit_without_matching_manifest_is_rejected(self):
        value = p.snapshot('protected', {})
        value['state'] = 'qos'
        with self.assertRaises(ValueError):
            p.validate_snapshot(value)

    def test_arbitrary_state_is_rejected(self):
        with self.assertRaises(ValueError):
            p.validate_snapshot({'profile': p.profile()['configVersion'], 'state': 'arbitrary-yaml'})


if __name__ == '__main__':
    unittest.main()
