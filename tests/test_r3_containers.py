"""离线回归测试：校验 R3 三类业务功能（identify / steer / video）容器化配置与打包可复现性。"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

from infra.containers.build import FUNCTIONS, stage_local

ROOT = Path(__file__).resolve().parents[1]
CONTAINERS = ROOT / 'infra' / 'containers'


class TestR3Containers(unittest.TestCase):
    def test_all_three_function_specs_and_files_complete(self) -> None:
        node_ports: set[int] = set()
        for name in FUNCTIONS:
            fdir = CONTAINERS / name
            for req in ('config.json', 'Dockerfile', 'entrypoint.py', 'k8s-manifest.yaml'):
                self.assertTrue((fdir / req).is_file(), f'Missing {req} in {fdir}')

            spec = json.loads((fdir / 'config.json').read_text(encoding='utf-8'))
            self.assertEqual(spec['version'], 'r3-container-function-spec-v1')
            self.assertEqual(spec['namespace'], 'r3-functions')
            self.assertTrue(spec['image'].startswith('local/r3-'))
            # 所有引用的源码文件必须真实存在
            for rel in spec['source_files']:
                self.assertTrue((ROOT / rel).is_file(), f'Missing source file {rel} for {name}')

            # K8s manifest 解析与关键约束检查
            docs = list(yaml.safe_load_all((fdir / 'k8s-manifest.yaml').read_text(encoding='utf-8')))
            deployments = [d for d in docs if d and d.get('kind') == 'Deployment']
            services = [d for d in docs if d and d.get('kind') == 'Service']
            self.assertEqual(len(deployments), 1)
            self.assertEqual(len(services), 1)

            container = deployments[0]['spec']['template']['spec']['containers'][0]
            self.assertEqual(container['image'], spec['image'])
            self.assertEqual(container['imagePullPolicy'], 'Never')
            self.assertIn('readinessProbe', container)
            self.assertIn('livenessProbe', container)

            # NodePort 不能互相冲突
            for port in services[0]['spec']['ports']:
                np = port['nodePort']
                self.assertNotIn(np, node_ports, f'Duplicate nodePort {np}')
                node_ports.add(np)

    def test_stage_local_reproducible_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for name in FUNCTIONS:
                staged = stage_local(name, out)
                self.assertTrue((staged / 'Dockerfile').is_file())
                self.assertTrue((staged / 'entrypoint.py').is_file())
                self.assertTrue((staged / 'config.json').is_file())
                self.assertTrue((staged / 'src' / 'services' / 'cnf_functions' / '__init__.py').is_file())

    def test_staged_functions_import_and_hash_without_agent_sources(self) -> None:
        """A build context must work independently of the repository's Agent package."""
        script = '''
import ast, importlib, json, pathlib, runpy, sys
stage = pathlib.Path(sys.argv[1])
kind = sys.argv[2]
sys.path.insert(0, str(stage / 'src'))
runpy.run_path(str(stage / 'entrypoint.py'), run_name='container_import_check')
profile = importlib.import_module(f'services.cnf_functions.{kind}.{kind}_profile')
from services.cnf_functions.common.sources import source_hashes
tree = ast.parse(pathlib.Path(profile.__file__).read_text())
names = next(ast.literal_eval(n.value) for n in ast.walk(tree)
             if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'files' for t in n.targets))
hashes = source_hashes(profile.__file__, names)
assert 'sources.py' in hashes
assert all(len(value) == 64 for value in hashes.values())
assert not any(name.startswith('services.cnf_agent') for name in sys.modules)
print(json.dumps({'kind': kind, 'hashed_sources': len(hashes)}))
'''
        with tempfile.TemporaryDirectory() as tmp:
            for name in FUNCTIONS:
                with self.subTest(function=name):
                    staged = stage_local(name, Path(tmp))
                    result = subprocess.run(
                        [sys.executable, '-I', '-c', script, str(staged), name],
                        cwd=tmp, capture_output=True, text=True, timeout=20,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
