"""Regression checks for R3 orchestrator Web backend, security guards, and HTTP routes."""
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from services.cluster_dashboard.server import Store, handler
from services.cnf_agent.orchestrator.web_backend import OrchestratorWebBackend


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
