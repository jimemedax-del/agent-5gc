"""离线回归测试：校验 R3 三类业务功能（identify / steer / video）容器化配置与打包可复现性。"""

from __future__ import annotations

import json
from pathlib import Path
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
                self.assertTrue((staged / 'src' / 'services' / 'cnf_agent' / '__init__.py').is_file())


if __name__ == '__main__':
    unittest.main()
