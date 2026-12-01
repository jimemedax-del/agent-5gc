"""Standard video task receipts with real media and isolated resource fixtures."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from services.cnf_functions.common.function_host import private_record
from services.cnf_functions.common.function_instance import PROFILE, RecordStore
from services.cnf_functions.common.function_mutations import MutatingFunctionInstance
from services.cnf_functions.video.media_tools import MediaTools, sha256
from services.cnf_functions.video.video_function import VideoFunction
from services.cnf_functions.video.video_profile import register
from tests.test_media_tools import FFMPEG, FFPROBE


class VideoProfileDeterminismTests(unittest.TestCase):
    def test_profile_identity_survives_independent_python_hash_seeds(self):
        repo = Path(__file__).resolve().parents[1]
        program = '''
import json,sys
from services.cnf_functions.common.function_instance import RecordStore
from services.cnf_functions.video.video_profile import register
v=json.load(sys.stdin)
print(register(RecordStore(v['state']),'unit-determinism',v['settings'],
    {'scope':'unit_fixture_not_live'})['ref'])
'''
        settings = json.loads((repo / 'infra/functions/video-processing.json').read_text())
        with TemporaryDirectory() as temp:
            refs = []
            for seed in ('0', '7'):
                result = subprocess.run([sys.executable, '-c', program], cwd=repo,
                    input=json.dumps({'state': str(Path(temp) / seed), 'settings': settings}),
                    env=dict(os.environ, PYTHONHASHSEED=seed, PYTHONDONTWRITEBYTECODE='1'),
                    capture_output=True, text=True, timeout=20,
                    **({'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}))
                self.assertEqual(result.returncode, 0, result.stderr)
                refs.append(result.stdout.strip())
            self.assertEqual(refs[0], refs[1], 'Init and serving processes must register the same immutable profile')


@unittest.skipUnless(FFMPEG and FFPROBE, 'Supply FFmpeg/ffprobe for actual video function tests')
class VideoFunctionTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = RecordStore(self.root / 'state')
        self.tools = MediaTools(FFMPEG, FFPROBE)
        self.settings = json.loads((Path(__file__).resolve().parents[1] / 'infra/functions/video-processing.json').read_text())
        self.profile = register(self.store, 'unit-video', self.settings, self.tools.identity())
        self.owner = self.store.put({'version': 'unit-test-owner', 'scope': 'unit_only_no_cluster'})
        self.generation = self.store.put({'version': 'unit-test-generation', 'scope': 'unit_only_no_cluster'})['ref']
        self.runtime = {'type': 'host_worker', 'host_ref': self.owner['ref'], 'worker_ref': self.generation,
                        'release_ref': self.profile['implementation_ref']}
        self.handler = VideoFunction(self.store, 'unit-video', self.profile, self.tools, self.settings, self.runtime, None)
        self.instance = MutatingFunctionInstance(self.store, self.profile['implementation_ref'], 'video_process', self.handler)
        resource_fixture = private_record(self.store, 'unit-resource-evidence', {'scope': 'unit_fixture_not_live'})
        p = patch('services.cnf_functions.video.video_function.worker_limits', return_value=resource_fixture)
        self.guard = p.start();self.addCleanup(p.stop)
        source = self.root / 'input.mp4'
        self.tools.run([FFMPEG, '-nostdin', '-v', 'error', '-n', '-f', 'lavfi', '-i',
            'testsrc2=size=640x360:rate=10:duration=1', '-f', 'lavfi', '-i',
            'sine=frequency=700:sample_rate=48000:duration=1', '-c:v', 'libx264', '-threads', '1',
            '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-movflags', '+faststart', str(source)])
        self.media = private_record(self.store, 'r3-video-media-v1', {'blob_ref': self.store.blob(source.read_bytes()),
            'service_id': 'unit-business', 'bytes': source.stat().st_size, 'sha256': sha256(source), 'origin': 'unit_local_file'})
        self.slot = private_record(self.store, 'r3-video-output-slot-v1', {'slot_id': uuid4().hex,
            'service_id': 'unit-business', 'instance_id': 'unit-video', 'owner_evidence_ref': self.owner['ref']})

    def request(self, task='unit-video-process', *, expired=False, slot=None):
        slot = slot or self.slot
        delivery = {'mode': 'artifact', 'output_endpoint_ref': None, 'consumer_service_id': None, 'binding_ref': None}
        plan = private_record(self.store, 'r3-video-delivery-plan-v1', {'service_id': 'unit-business',
            'output_slot_ref': slot['ref'], 'delivery': delivery})
        projection = {'version': 'r3-video-process-request-v1', 'task_id': task, 'operation_id': 'unit-op',
            'service_id': 'unit-business', 'input_media_ref': self.media['ref'], 'output_slot_ref': slot['ref'],
            'instance_id': None, 'route_ref': None, 'profile_ref': self.profile['ref'],
            'profile': {k: self.profile[k] for k in PROFILE | {'resource_contract_ref'}},
            'delivery_ref': plan['ref'], 'delivery': delivery}
        at = datetime.now(timezone.utc)
        expiry = (at + timedelta(minutes=-1 if expired else 10)).isoformat()
        observed = self.store.put({'version': 'r3-observation-v1', 'mode': 'observed', 'observed_at': at.isoformat(),
            'expires_at': (at + timedelta(minutes=20)).isoformat(),
            **{k: {'status': 'unavailable', 'scope': None, 'items': [], 'evidence_refs': [], 'issues': ['unit_fixture_no_cluster']}
               for k in ['nodes', 'instances', 'ue_sessions', 'service_bindings', 'policies', 'capacity']},
            'issues': ['Unit test only; not live execution evidence']})
        rules = {self.store.get(ref)['kind']: ref for ref in self.store.get(self.profile['capability_contract_ref'])['preconditions']}
        state = self.store.put({'state': 'absent', 'configuration_ref': None, 'runtime_identity_ref': self.generation,
            'observed_at': at.isoformat(), 'evidence_refs': [self.owner['ref']]})
        scope = self.store.put({'version': 'r3-resource-scope-v1', 'cluster_ref': None, 'observation_ref': observed['ref'],
            'resources': [{'resource_ref': slot['ref'], 'kind': 'media_output', 'base_state': 'absent',
                'state_ref': state['ref'], 'owner_service_ids': ['unit-business'], 'dependent_service_ids': [],
                'allowed_actions': ['create'], 'rule_refs': rules, 'evidence_refs': [self.owner['ref']]}],
            'impact_service_ids': ['unit-business'], 'evidence_refs': [self.owner['ref']]})
        basis = self.store.put({'version': 'unit-test-plan', 'scope': 'unit_no_cluster'})
        boundary = self.store.put({'version': 'r3-controlled-test-scope-v1', 'basis_ref': basis['ref'],
            'purpose': 'capability', 'deferred_steps': [], 'allowed_requests': [projection],
            'resource_scope_ref': scope['ref'], 'impact_service_ids': ['unit-business'], 'expires_at': expiry,
            'evidence_refs': [self.owner['ref']]})
        context = self.store.put({'version': 'r3-dispatch-context-v1', 'operation_id': 'unit-op',
            'origin': {'kind': 'controlled_test', 'ref': boundary['ref']}, 'task_id': task,
            'request_projection': projection, 'accepted_intent_ref': None, 'allowed_effects': ['read', 'create_output'],
            'resource_scope_ref': scope['ref'], 'impact_service_ids': ['unit-business'], 'expires_at': expiry})
        return self.store.put({**projection, 'execution_context_ref': context['ref']})

    def test_real_processed_artifact_has_formal_decode_measurement_and_immutable_replay(self):
        request = self.request()
        value = self.instance.invoke(request)
        self.assertEqual((value['status'], value['change_state']), ('completed', 'changed'), value)
        result = value['result']
        self.assertEqual(result['output_state'], 'complete')
        self.assertEqual(result['verification']['status'], 'verified')
        self.assertEqual(self.store.get(result['verification']['measurement_ref'])['conclusion'], 'met')
        self.assertEqual(result['delivery']['status'], 'not_required')
        self.assertEqual(result['output_info']['video_tracks'][0]['frame_count'], 10)
        self.assertEqual(len(result['output_info']['audio_tracks']), 1)
        self.assertEqual(self.instance.invoke(request), value)
        conflicting = self.instance.invoke(self.request(task='another-task-same-slot'))
        self.assertEqual((conflicting['status'], conflicting['change_state']), ('not_executed', 'none'))

    def test_expired_context_does_not_reach_the_tool_or_materialize_output(self):
        value = self.instance.invoke(self.request(expired=True))
        self.assertEqual((value['status'], value['change_state']), ('not_executed', 'none'))
        self.guard.assert_not_called()
        self.assertEqual(list((self.store.root / 'outputs').glob('*')), [])

    def test_foreign_business_slot_is_not_materialized(self):
        slot = private_record(self.store, 'r3-video-output-slot-v1', {**self.slot['content'], 'service_id': 'another-business'})
        value = self.instance.invoke(self.request(slot=slot))
        self.assertEqual((value['status'], value['change_state']), ('not_executed', 'none'))
        self.assertEqual(list((self.store.root / 'outputs').glob('*')), [])


if __name__ == '__main__':
    unittest.main()
