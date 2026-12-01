"""Source separation and immutable release compatibility, without a live cluster."""
import ast
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from services.cnf_agent.orchestrator.remote_assure_exec import _release_packages

ROOT = Path(__file__).resolve().parents[1]


class FunctionLayoutTests(unittest.TestCase):
    def test_current_r3_planning_and_dry_run_work_with_legacy_imports_blocked(self):
        """Importing current entry points and completing a turn must not load old workflows."""
        script = '''
import pathlib, sys, tempfile, time
sys.path.insert(0, sys.argv[1])
class BlockHistoricalAgent:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'services.cnf_agent_legacy' or fullname.startswith('services.cnf_agent_legacy.'):
            raise AssertionError('Current R3 imported a historical Agent module: ' + fullname)
sys.meta_path.insert(0, BlockHistoricalAgent())
import services.cnf_agent.orchestrator.__main__
import services.cluster_dashboard.server
from services.cnf_agent.orchestrator.web_backend import OrchestratorWebBackend
with tempfile.TemporaryDirectory() as tmp:
    root = pathlib.Path(tmp)
    backend = OrchestratorWebBackend(enabled=False, config_path=root/'missing-config.json',
                                     saved_dir=root/'saved', upload_dir=root/'uploads')
    for mode in ['plan', 'dry_run']:
        job = backend.start_run({'mode': mode, 'provider': 'rule',
            'messages': ['为 UE1 开通边缘视频处理业务，要求下行带宽不低于 5 Mbps']})
        deadline = time.monotonic() + 10
        while True:
            result = backend.get_job(job['id'])
            if result['status'] != 'running':
                break
            assert time.monotonic() < deadline, 'Offline turn timed out'
            time.sleep(0.01)
        assert result['status'] == 'completed' and result['passed'], result.get('error')
assert not any(name.startswith('services.cnf_agent_legacy') for name in sys.modules)
print('R3 planning and dry run passed with historical imports blocked')
'''
        result = subprocess.run([sys.executable, '-I', '-c', script, str(ROOT)],
                                cwd=ROOT, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_functions_do_not_import_agent_implementation(self):
        for path in (ROOT / 'services/cnf_functions').rglob('*.py'):
            tree = ast.parse(path.read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or '']
                elif isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                self.assertFalse(any(name.startswith('services.cnf_agent') for name in names), str(path))

    def test_assure_driver_supports_all_three_release_layouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(_release_packages(root))
            for directory, expected in [
                ('services/cnf_agent', ('services.cnf_agent', 'services.cnf_agent')),
                ('services/cnf_agent/runtime', ('services.cnf_agent.runtime', 'services.cnf_agent.runtime')),
                ('services/cnf_functions/assure', ('services.cnf_functions.assure', 'services.cnf_functions.common')),
            ]:
                path = root / directory / 'assure_instance.py'
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
                self.assertEqual(_release_packages(root), expected)

    def test_verification_workers_load_modules_from_selected_release_layout(self):
        for filename in ['verify-assure-instance.py', 'verify-identify-instance.py',
                         'verify-steer-instance.py', 'verify-video-instance.py']:
            with self.subTest(worker=filename):
                source = ROOT / 'agent/services/cnf_agent/orchestrator/video_verification.py' if filename == 'verify-video-instance.py' else ROOT / 'scripts' / filename
                tree = ast.parse(source.read_text(encoding='utf-8'))
                helper = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_release_module')
                namespace = {'Path': Path}
                exec(compile(ast.Module(body=[helper], type_ignores=[]), filename, 'exec'), namespace)
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    for directory, package in [
                        ('services/cnf_agent', 'services.cnf_agent'),
                        ('services/cnf_agent/runtime', 'services.cnf_agent.runtime'),
                        ('services/cnf_functions/common', 'services.cnf_functions.common'),
                    ]:
                        path = root / directory / 'function_instance.py'
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.touch()
                        with patch('importlib.import_module') as load:
                            namespace['_release_module'](root, 'common', 'function_instance')
                            load.assert_called_once_with(package + '.function_instance')

    def test_deployment_bundles_contain_function_packages_and_source_resolver(self):
        for name in ['identify', 'steer', 'video', 'assure']:
            namespace = runpy.run_path(str(ROOT / 'scripts' / f'deploy-{name}-instance.py'))
            files = namespace['FILES']
            self.assertIn('services/cnf_functions/common/sources.py', files)
            self.assertIn(f'services/cnf_functions/{name}/__init__.py', files)
            self.assertTrue(all((ROOT / rel).is_file() for rel in files))
            self.assertFalse(any(rel.startswith('services/cnf_agent/') for rel in files))
