"""Regression checks for R3 orchestrator Web backend, security guards, and HTTP routes."""
from http.server import ThreadingHTTPServer
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from services.cluster_dashboard.server import Store, handler
from services.cnf_agent.orchestrator.web_backend import OrchestratorWebBackend
from services.cnf_agent.orchestrator.k8s_runtime import FunctionPodStatus, LifecycleActionResult


class OrchestratorWebBackendTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.backend = OrchestratorWebBackend(
            enabled=True,
            saved_dir=root / 'saved',
            upload_dir=root / 'uploads',
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _wait_done(self, job_id: str, timeout: float = 10.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = self.backend.get_job(job_id)
            if job['status'] != 'running':
                return job
            time.sleep(0.05)
        self.fail('job did not finish in time')

    def test_dry_run_completes_and_requires_explicit_save(self):
        job = self.backend.start_run({
            'messages': [
                '为 UE1 开通边缘视频处理业务，要求下行带宽不低于 5 Mbps',
                '为 UE2 开通核心网大传输业务，下行带宽限制在 4 Mbps 以内',
            ],
            'mode': 'dry_run',
            'provider': 'rule',
        })
        done = self._wait_done(job['id'])
        self.assertEqual(done['status'], 'completed')
        self.assertTrue(done['passed'])
        self.assertFalse(done['saved'])
        # 未点击保存前，历史列表为空
        self.assertEqual(self.backend.state()['saved'], [])

        # 显式保存后进入持久化历史
        res = self.backend.save_job(job['id'])
        self.assertTrue(res['saved'])
        self.assertEqual(len(self.backend.state()['saved']), 1)

        report = self.backend.get_report(job['id'])
        self.assertTrue(report['passed'])
        self.assertEqual(report['mode'], 'dry_run')

    def test_non_business_input_is_blocked(self):
        job = self.backend.start_run({
            'messages': ['你是谁'],
            'mode': 'dry_run',
            'provider': 'rule',
        })
        done = self._wait_done(job['id'])
        self.assertEqual(done['status'], 'blocked')
        self.assertFalse(done['passed'])
        stage2 = next(s for s in done['stages'] if s['id'] == 'plan')
        stage3 = next(s for s in done['stages'] if s['id'] == 'execute')
        self.assertEqual(stage2['status'], 'fail')
        self.assertEqual(stage3['status'], 'skip')

    def test_overbudget_input_is_blocked(self):
        job = self.backend.start_run({
            'messages': [
                '为 UE1 开通边缘视频处理业务，下行不低于 7 Mbps',
                '为 UE2 开通核心网大传输业务，下行不低于 5 Mbps',
            ],
            'mode': 'dry_run',
            'provider': 'rule',
        })
        done = self._wait_done(job['id'])
        self.assertEqual(done['status'], 'blocked')
        self.assertFalse(done['passed'])

    def test_replay_mode_blocks_live_and_k8s_mutation(self):
        replay = OrchestratorWebBackend(enabled=False, saved_dir=Path(self._tmp.name) / 's2', upload_dir=Path(self._tmp.name) / 'u2')
        with self.assertRaises(RuntimeError):
            replay.start_run({'messages': ['UE1 视频 5 Mbps'], 'mode': 'live', 'provider': 'rule'})
        with self.assertRaises(RuntimeError):
            replay.k8s_action({'action': 'toggle_video'})

    def test_traffic_busy_blocks_live_run(self):
        busy_backend = OrchestratorWebBackend(
            enabled=True,
            traffic_busy_fn=lambda: True,
            saved_dir=Path(self._tmp.name) / 's3',
            upload_dir=Path(self._tmp.name) / 'u3',
        )
        with self.assertRaises(RuntimeError):
            busy_backend.start_run({'messages': ['UE1 视频 5 Mbps'], 'mode': 'live', 'provider': 'rule'})

    def test_video_upload_validation(self):
        ok = self.backend.upload_video('demo.mp4', b'\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00')
        self.assertIn('uploadId', ok)
        self.assertEqual(ok['filename'], 'demo.mp4')
        with self.assertRaises(ValueError):
            self.backend.upload_video('bad.txt', b'\x00\x00\x00\x18ftypmp42')
        with self.assertRaises(ValueError):
            self.backend.upload_video('fake.mp4', b'not a real mp4 payload')

    def test_state_never_exposes_secrets(self):
        dumped = json.dumps(self.backend.state(), ensure_ascii=False)
        self.assertNotIn('api_key', dumped)
        self.assertNotIn('kubeconfig', dumped)

    def _function_statuses(self):
        return {
            kind: FunctionPodStatus(
                kind=kind, deployment=deployment, pod_name=deployment + '-1',
                node_name='ran-test' if kind == 'video_process' else 'lhm-virtual-machine',
                pod_ip='10.42.0.10', phase='Running', ready=True,
                replicas_desired=1, replicas_ready=1, cpu_request_m=cpu, mem_request_mi=mem,
            )
            for kind, deployment, cpu, mem in [
                ('identify', 'r3-identify', 100, 64),
                ('steer', 'r3-steer', 100, 64),
                ('video_process', 'r3-video', 250, 128),
            ]
        }

    @patch('services.cnf_agent.orchestrator.web_backend.K8sRuntimeDriver', autospec=True)
    def test_k8s_status_uses_runtime_contract_and_counts_unready_reservations(self, factory):
        statuses = self._function_statuses()
        factory.return_value.list_function_status.return_value = statuses
        status = self.backend.k8s_status()
        factory.assert_called_once_with(kubeconfig_path=self.backend.kubeconfig.resolve())
        self.assertTrue(status['available'])
        self.assertEqual(status['functions']['video_process']['readyReplicas'], 1)
        self.assertEqual(status['cpuReservedM'], 450)
        # A pending replica still requests CPU; it is neither ready nor sleeping.
        statuses['video_process'] = replace(statuses['video_process'], ready=False, replicas_ready=0)
        status = self.backend.k8s_status()
        self.assertFalse(status['functions']['video_process']['ready'])
        self.assertTrue(status['videoActive'])
        self.assertEqual(status['cpuReservedM'], 450)
        statuses['video_process'] = replace(statuses['video_process'], replicas_desired=2)
        self.assertEqual(self.backend.k8s_status()['cpuReservedM'], 700)
        statuses['video_process'] = replace(statuses['video_process'], replicas_desired=0, cpu_request_m=0)
        status = self.backend.k8s_status()
        self.assertFalse(status['videoActive'])
        self.assertEqual(status['cpuReservedM'], 200)
        self.assertEqual(status['cpuSavedPct'], 55.6)

    @patch('services.cnf_agent.orchestrator.web_backend.K8sRuntimeDriver', autospec=True)
    def test_k8s_unavailable_does_not_invent_running_state(self, factory):
        factory.side_effect = RuntimeError('cluster unavailable')
        for backend in [self.backend, OrchestratorWebBackend(enabled=False)]:
            status = backend.k8s_status()
            self.assertFalse(status['available'])
            self.assertIsNone(status['videoActive'])
            self.assertIsNone(status['cpuReservedM'])
            self.assertEqual(status['functions'], {})

    @patch('services.cnf_agent.orchestrator.web_backend.K8sRuntimeDriver', autospec=True)
    def test_k8s_actions_use_runtime_methods_and_convert_elapsed_seconds(self, factory):
        driver = factory.return_value
        statuses = self._function_statuses()
        driver.list_function_status.return_value = statuses
        result = LifecycleActionResult(
            kind='video_process', deployment='r3-video', action='scaled_down',
            previous_node='ran-test', target_node=None, previous_replicas=1,
            target_replicas=0, pod_ip=None, ready=True, elapsed_s=1.25,
        )
        driver.scale_function.return_value = result
        driver.ensure_function_on_node.return_value = result
        # Even an unready desired replica must be scaled down, rather than woken.
        statuses['video_process'] = replace(statuses['video_process'], ready=False, replicas_ready=0)
        response = self.backend.k8s_action({'action': 'toggle_video'})
        driver.scale_function.assert_called_once_with('video_process', 0)
        self.assertEqual(response['elapsedMs'], 1250)
        self.assertIn('1.25 s', response['message'])
        statuses['video_process'] = replace(statuses['video_process'], replicas_desired=0, node_name=None)
        self.backend.k8s_action({'action': 'toggle_video'})
        driver.ensure_function_on_node.assert_called_with('video_process', 'ran-test')
        statuses['video_process'] = replace(statuses['video_process'], replicas_desired=1, node_name='ran-test')
        self.backend.k8s_action({'action': 'migrate_video'})
        driver.ensure_function_on_node.assert_called_with('video_process', 'lhm-virtual-machine')

    @patch('services.cnf_agent.orchestrator.web_backend.run_live_agent_chain')
    def test_live_failure_surfaces_assurance_errors_and_marks_execute_failed(self, mock_live):
        mock_live.return_value = {
            'passed': False,
            'dag_waves': [[{'function_id': 'traffic-identification', 'node': 'lhm-virtual-machine', 'service_id': 'svc-1'}]],
            'timings_ms': {'live_apply_and_verify_ms': 38821.0, 'orchestrate_and_apply_ms': 61447.0},
            'live_execution': {
                'ok': False,
                'baseline_restored': False,
                'measurements': [],
                'errors': ['timed out'],
            },
            'video_e2e': {
                'passed': False,
                'skipped': True,
                'reason': '前置原生保障策略下发或核验未通过，已熔断跳过边缘视频发流验证。',
            },
        }
        job = self.backend.start_run({
            'messages': ['为 UE1 开通边缘视频处理业务，下行保障 5 Mbps'],
            'mode': 'live',
            'provider': 'rule',
        })
        done = self._wait_done(job['id'])
        self.assertEqual(done['status'], 'failed')
        self.assertFalse(done['passed'])
        stage_exec = next(s for s in done['stages'] if s['id'] == 'execute')
        stage_rec = next(s for s in done['stages'] if s['id'] == 'recover')
        self.assertEqual(stage_exec['status'], 'fail')
        self.assertEqual(stage_rec['status'], 'fail')
        joined = '\n'.join(done['summaryLines'])
        self.assertIn('timed out', joined)
        self.assertIn('已跳过', joined)
        self.assertIn('撤场告警', joined)


class AgentHttpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(source='replay', snapshot_file=None)
        self.store.agent = OrchestratorWebBackend(
            enabled=True,
            saved_dir=Path(self._tmp.name) / 'saved',
            upload_dir=Path(self._tmp.name) / 'uploads',
        )
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), lambda *args: None)
        self.port = self.server.server_port
        self.server.RequestHandlerClass = handler(self.store, self.port)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f'http://127.0.0.1:{self.port}'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self._tmp.cleanup()

    def test_assets_served_and_legacy_kubectl_ai_gone(self):
        for path in ['/agent.js', '/agent.css', '/api/agent/state']:
            with urlopen(self.base + path) as response:
                self.assertEqual(response.status, 200)
        for path in ['/bin/kubectl-ai.exe', '/api/agent/sessions', '/api/agent/start', '/api/traffic', '/traffic.js']:
            with self.assertRaises(HTTPError) as caught:
                urlopen(self.base + path)
            self.assertEqual(caught.exception.code, 404)

    def test_token_and_cross_site_validation(self):
        for headers in [
            {},
            {'X-Agent-Token': self.store.agent.token, 'Sec-Fetch-Site': 'cross-site', 'Content-Type': 'application/json'},
            {'X-Agent-Token': self.store.agent.token, 'Origin': 'https://outside.example', 'Content-Type': 'application/json'},
        ]:
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(self.base + '/api/agent/run', data=b'{}', headers=headers))
            self.assertEqual(caught.exception.code, 403)

    def test_http_dry_run_save_and_report_export(self):
        headers = {'X-Agent-Token': self.store.agent.token, 'Content-Type': 'application/json'}
        body = json.dumps({
            'messages': ['为 UE1 开通边缘视频处理业务，下行不低于 5 Mbps'],
            'mode': 'dry_run',
            'provider': 'rule',
        }).encode('utf-8')
        with urlopen(Request(self.base + '/api/agent/run', data=body, headers=headers)) as resp:
            self.assertEqual(resp.status, 202)
            created = json.loads(resp.read().decode('utf-8'))

        job_id = created['id']
        for _ in range(50):
            with urlopen(self.base + f'/api/agent/jobs/{job_id}') as resp:
                job = json.loads(resp.read().decode('utf-8'))
            if job['status'] != 'running':
                break
            time.sleep(0.05)
        self.assertEqual(job['status'], 'completed')

        with urlopen(Request(self.base + f'/api/agent/jobs/{job_id}/save', data=b'{}', headers=headers)) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(json.loads(resp.read().decode('utf-8'))['saved'])

        with urlopen(self.base + f'/api/agent/jobs/{job_id}/report') as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn('attachment;', resp.headers.get('Content-Disposition', ''))
            report = json.loads(resp.read().decode('utf-8'))
            self.assertTrue(report['passed'])


if __name__ == '__main__':
    unittest.main()
