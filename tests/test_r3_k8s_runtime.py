"""离线单测：校验基于 kubeconfig 的 K8sRuntimeDriver（节点感知、时延选点、按需启停与迁移）。"""

from __future__ import annotations

from types import SimpleNamespace
import unittest

from services.cnf_agent.orchestrator.k8s_runtime import (
    K8sRuntimeDriver,
    parse_cpu_millicores,
    parse_memory_mib,
)


def _node(name: str, ip: str, cpu: str = '4', mem: str = '4096Mi', ready: bool = True):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        status=SimpleNamespace(
            addresses=[SimpleNamespace(type='InternalIP', address=ip)],
            conditions=[SimpleNamespace(type='Ready', status='True' if ready else 'False')],
            allocatable={'cpu': cpu, 'memory': mem},
        ),
    )


def _pod(name: str, app: str, node: str, ip: str, cpu_req: str = '100m', mem_req: str = '64Mi', ready: bool = True):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, labels={'app.kubernetes.io/name': app}, deletion_timestamp=None),
        spec=SimpleNamespace(
            node_name=node,
            containers=[SimpleNamespace(resources=SimpleNamespace(requests={'cpu': cpu_req, 'memory': mem_req}))],
        ),
        status=SimpleNamespace(
            phase='Running',
            pod_ip=ip,
            conditions=[SimpleNamespace(type='Ready', status='True' if ready else 'False')],
        ),
    )


def _dep(name: str, replicas: int):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        spec=SimpleNamespace(replicas=replicas),
        status=SimpleNamespace(ready_replicas=replicas),
    )


class _FakeK8sApis:
    def __init__(self) -> None:
        self.nodes = [
            _node('lhm-virtual-machine', '192.168.244.128', '4', '4096Mi', True),
            _node('ran-test', '192.168.244.130', '4', '4096Mi', True),
        ]
        self.deploys = {
            'r3-identify': _dep('r3-identify', 1),
            'r3-steer': _dep('r3-steer', 1),
            'r3-video': _dep('r3-video', 1),
        }
        self.pods = {
            'r3-identify': _pod('r3-identify-1', 'r3-identify', 'lhm-virtual-machine', '10.42.0.10', '100m', '64Mi'),
            'r3-steer': _pod('r3-steer-1', 'r3-steer', 'lhm-virtual-machine', '10.42.0.11', '100m', '64Mi'),
            'r3-video': _pod('r3-video-1', 'r3-video', 'ran-test', '10.42.2.20', '250m', '128Mi'),
        }

    def list_node(self):
        return SimpleNamespace(items=self.nodes)

    def list_pod_for_all_namespaces(self):
        return SimpleNamespace(items=[p for p in self.pods.values() if p is not None])

    def list_namespaced_pod(self, namespace: str, **kwargs):
        self.pod_request_timeout = kwargs.get('_request_timeout')
        return SimpleNamespace(items=[p for p in self.pods.values() if p is not None])

    def list_namespaced_deployment(self, namespace: str, **kwargs):
        self.deployment_request_timeout = kwargs.get('_request_timeout')
        return SimpleNamespace(items=list(self.deploys.values()))

    def patch_namespaced_deployment(self, name: str, namespace: str, body: dict):
        spec = body.get('spec', {})
        if 'replicas' in spec:
            reps = spec['replicas']
            self.deploys[name] = _dep(name, reps)
            if reps == 0:
                self.pods[name] = None
            else:
                target_node = (
                    spec.get('template', {}).get('spec', {}).get('nodeSelector', {}).get('kubernetes.io/hostname')
                    or (self.pods[name].spec.node_name if self.pods[name] else 'lhm-virtual-machine')
                )
                self.pods[name] = _pod(f'{name}-new', name, target_node, '10.42.0.99')


class TestK8sRuntimeDriver(unittest.TestCase):
    def test_function_queries_have_bounded_network_timeouts(self) -> None:
        fake = _FakeK8sApis()
        driver = K8sRuntimeDriver(core_api=fake, apps_api=fake)
        driver.list_function_status()
        self.assertEqual(fake.pod_request_timeout, (3, 8))
        self.assertEqual(fake.deployment_request_timeout, (3, 8))

    def test_quantity_parsers(self) -> None:
        self.assertEqual(parse_cpu_millicores('250m'), 250)
        self.assertEqual(parse_cpu_millicores('2'), 2000)
        self.assertAlmostEqual(parse_memory_mib('512Mi'), 512.0)
        self.assertAlmostEqual(parse_memory_mib('1Gi'), 1024.0)

    def test_latency_placement_reuse_migrate_and_scale_up(self) -> None:
        fake = _FakeK8sApis()
        driver = K8sRuntimeDriver(core_api=fake, apps_api=fake)
        nodes = driver.list_nodes()
        self.assertEqual(len(nodes), 2)

        def fake_probe(ip: str, port: int, *, samples: int = 3, timeout_s: float = 1.5):
            return (True, (1.2, 1.3, 1.4)) if ip.endswith('.130') else (True, (2.0, 2.1, 2.2))

        # 1. ran-test 更快且 video 已在 ran-test -> reuse
        lats = driver.measure_node_latencies(nodes, probe_fn=fake_probe)
        dec = driver.select_fastest_node('video_process', nodes, lats, driver.list_function_status())
        self.assertEqual(dec.selected_node, 'ran-test')
        self.assertEqual(dec.action_plan, 'reuse')
        res_reuse = driver.ensure_function_on_node('video_process', dec.selected_node)
        self.assertEqual(res_reuse.action, 'reused')

        # 2. ran-test 注入 +120ms 劣化 -> 选择更快的 lhm-virtual-machine 并触发 migrate
        lats_slow = driver.measure_node_latencies(nodes, injected_delays_ms={'ran-test': 120.0}, probe_fn=fake_probe)
        dec_mig = driver.select_fastest_node('video_process', nodes, lats_slow, driver.list_function_status())
        self.assertEqual(dec_mig.selected_node, 'lhm-virtual-machine')
        self.assertEqual(dec_mig.action_plan, 'migrate')
        res_mig = driver.ensure_function_on_node('video_process', dec_mig.selected_node)
        self.assertEqual(res_mig.action, 'migrated')
        self.assertEqual(res_mig.target_node, 'lhm-virtual-machine')

        # 3. 缩容到 0 后再次选点 -> scale_up 并准确反映资源回收
        res_down = driver.scale_function('video_process', 0)
        self.assertEqual(res_down.action, 'scaled_down')
        snap = driver.snapshot_r3_resources()
        self.assertEqual(snap['active_count'], 2)
        self.assertEqual(snap['cpu_request_m'], 200)

        dec_up = driver.select_fastest_node('video_process', nodes, lats, driver.list_function_status())
        self.assertEqual(dec_up.action_plan, 'scale_up')
        res_up = driver.ensure_function_on_node('video_process', dec_up.selected_node)
        self.assertEqual(res_up.action, 'scaled_up')
        self.assertEqual(res_up.target_node, 'ran-test')


if __name__ == '__main__':
    unittest.main()
