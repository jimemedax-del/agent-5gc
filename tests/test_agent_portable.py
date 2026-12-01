"""Run the canonical Agent independently with development imports blocked."""
import ast
import json
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]



class PortableAgentTests(unittest.TestCase):
    def test_canonical_source_is_agent_without_duplicate_active_services(self):
        from services.cnf_agent.orchestrator import web_backend
        from services.cluster_dashboard import server
        canonical = (ROOT / 'agent').resolve()
        self.assertTrue(Path(web_backend.__file__).resolve().is_relative_to(canonical))
        self.assertTrue(Path(server.__file__).resolve().is_relative_to(canonical))
        self.assertFalse((ROOT / 'services/cnf_agent').exists())
        self.assertFalse((ROOT / 'services/cluster_dashboard').exists())

    def test_rule_bandwidth_direction_keeps_explicit_upper_and_lower_bounds(self):
        from services.cnf_agent.orchestrator.catalog import build_r3_catalog
        from services.cnf_agent.orchestrator.contracts import IntentInput, ModelInput, UserMessageRecord
        from services.cnf_agent.orchestrator.planner import RuleBaselinePlanner
        from services.cnf_agent.orchestrator.web_backend import _default_fixture_snapshot
        for phrase, minimum, maximum in [
            ('下行限制在4 Mbps以内', None, 4),
            ('下行带宽不超过4 Mbps', None, 4),
            ('下行上限4 Mbps', None, 4),
            ('下行不低于5 Mbps', 5, None),
            ('上行至少5 Mbps', 5, None),
        ]:
            with self.subTest(phrase=phrase):
                intent = IntentInput(input_ref='unit-intent', session_id='unit', revision=1,
                    messages=(UserMessageRecord(id='m1', text='UE1 视频业务，' + phrase),), request_message_ids=('m1',))
                model = ModelInput(input_ref='unit-model', session_id='unit', intent_input=intent,
                                   catalog=build_r3_catalog(), observation=_default_fixture_snapshot())
                target = RuleBaselinePlanner().propose(model).intents[0].intent.bandwidth_targets[0]
                self.assertEqual(target.min_mbps, minimum)
                self.assertEqual(target.max_mbps, maximum)

    def test_live_bridge_keeps_remote_paths_posix_and_runs_packaged_video_module(self):
        """Exercise the Windows controller bridge without touching the cluster."""
        from services.cnf_agent.orchestrator import live_runner
        from services.cnf_agent.orchestrator.catalog import build_r3_catalog
        from services.cnf_agent.orchestrator.web_backend import _default_fixture_snapshot
        snapshot = _default_fixture_snapshot().model_copy(update={'mode': 'observed'})
        calls = []

        def remote_result(command, **kwargs):
            calls.append(command)
            if command[0] == 'ssh':
                config = ast.literal_eval(kwargs['input'].splitlines()[0].removeprefix('CFG = '))
                self.assertTrue(config['assure_state_dir'].startswith('/'))
                self.assertNotIn('\\', config['assure_state_dir'])
                self.assertIn('/instances/', config['assure_state_dir'])
                result = {'ok': True, 'baseline_restored': True, 'measurements': [], 'exec_elapsed_ms': 1}
            else:
                self.assertEqual(command[1:3], ['-m', 'services.cnf_agent.orchestrator.video_verification'])
                self.assertIn('--runtime-config', command)
                self.assertFalse(any('results/' in item or 'scripts/' in item for item in command))
                directory = Path(command[command.index('--out') + 1])
                directory.mkdir(parents=True)
                result = {'passed': True, 'delivery_measurement_ref': 'unit-delivery'}
                (directory / 'summary.json').write_text(json.dumps(result), encoding='utf-8')
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(result), stderr='')

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(live_runner.ClusterPerceptor, 'observe', return_value=(snapshot, build_r3_catalog())), \
                patch.object(live_runner, 'ExperimentWindow') as lock, \
                patch.object(live_runner.subprocess, 'run', side_effect=remote_result):
            lock.return_value.__enter__.return_value.evidence = {'held': True}
            result = live_runner.run_live_agent_chain(
                ['为 UE1 开通边缘视频处理业务，下行不低于5 Mbps'], provider_name='rule',
                video_sample_path=ROOT / 'agent/assets/sample.mp4', evidence_dir=Path(tmp) / 'run')
            self.assertTrue(result['passed'])
            self.assertEqual(len(calls), 2)

    def test_agent_runs_without_repository_scripts_history_or_function_sources(self):
        script = '''
import json, pathlib, sys, tempfile, threading, time
from http.server import ThreadingHTTPServer
from urllib.request import urlopen
root = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root))
class BlockDevelopmentPackages:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith(('services.cnf_agent_legacy', 'services.cnf_functions', 'tests', 'scripts')):
            raise AssertionError('Portable app loaded development code: ' + fullname)
sys.meta_path.insert(0, BlockDevelopmentPackages())
from services.cnf_agent.runtime.configuration import runtime_configuration
from services.cnf_agent.orchestrator.web_backend import OrchestratorWebBackend
from services.cnf_agent.orchestrator import video_verification
from services.cluster_dashboard.server import Store, handler
cfg = runtime_configuration()
assert cfg.local_path('builtin_video').is_file()
assert str(cfg.local_path('state_dir')).startswith(str(root))
assert 'results/' not in json.dumps(cfg.data)
backend = OrchestratorWebBackend(enabled=False, config_path=root/'config/missing.json')
for mode in ('plan', 'dry_run'):
    job = backend.start_run({'mode':mode,'provider':'rule',
                            'messages':['为 UE1 开通边缘视频处理业务，下行不低于 5 Mbps']})
    deadline = time.monotonic()+10
    while True:
        result = backend.get_job(job['id'])
        if result['status'] != 'running':break
        assert time.monotonic() < deadline
        time.sleep(.01)
    assert result['status']=='completed' and result['passed'], result.get('error')
store = Store(source='replay', snapshot_file=None)
server = ThreadingHTTPServer(('127.0.0.1',0), lambda *args: None)
server.RequestHandlerClass=handler(store,server.server_port)
thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
try:
    for path in ('/healthz','/','/app.js','/agent.js','/agent.css','/style.css','/api/agent/state'):
        with urlopen(f'http://127.0.0.1:{server.server_port}'+path, timeout=5) as response:
            assert response.status == 200
finally:
    server.shutdown();server.server_close();thread.join()
    store.agent.close();backend.close()
for name,module in list(sys.modules.items()):
    if name.startswith('services.') and getattr(module,'__file__',None):
        assert pathlib.Path(module.__file__).resolve().is_relative_to(root), (name,module.__file__)
print('Portable imports, video resource, planning, dry run and Web routes passed')
'''
        with tempfile.TemporaryDirectory(prefix='cnf-portable-') as tmp:
            target = Path(tmp) / 'Agent app'
            shutil.copytree(ROOT / 'agent', target, ignore=shutil.ignore_patterns(
                '.venv', '__pycache__', 'var', '*.pyc', '*.local.json', 'kubeconfig.yaml'))
            for unwanted in ('scripts', 'tests', 'results', 'infra', '.work', '.venv',
                             'services/cnf_agent_legacy', 'services/cnf_functions'):
                self.assertFalse((target / unwanted).exists(), unwanted)
            child = subprocess.run([sys.executable, '-I', '-c', script, str(target)],
                                   cwd=target, capture_output=True, text=True, timeout=25)
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)



if __name__ == '__main__':
    unittest.main()
