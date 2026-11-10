"""Regression checks for local agent forwarding, confirmation and request replay."""
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from services.cnf_agent.dashboard_backend import Backend
from services.cluster_dashboard.server import Store, handler


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.backend = Backend()
        self.backend.process = Mock()
        self.backend.process.poll.return_value = None
        self.backend.snapshot = Mock(return_value={'agentState': 'done', 'messages': []})
        self.backend.request = Mock(return_value={})

    def value(self, **fields):
        return {'instance': self.backend.instance, 'requestId': 'a' * 32, **fields}

    def test_duplicate_send_forwards_once(self):
        value = self.value(session='session-1', text='查询节点')
        self.backend.mutate('send', value)
        self.backend.mutate('send', value)
        self.backend.request.assert_called_once_with('/api/sessions/session-1/send-message', {'q': '查询节点'}, 'POST')

    def test_uncertain_send_is_never_replayed(self):
        self.backend.request.side_effect = TimeoutError()
        value = self.value(session='session-1', text='查询节点')
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                self.backend.mutate('send', value)
        self.assertEqual(self.backend.request.call_count, 1)

    def test_new_request_id_cannot_duplicate_a_message_before_upstream_consumes_it(self):
        self.backend.mutate('send', self.value(session='session-1', text='查询节点'))
        value = dict(self.value(session='session-1', text='查询节点'), requestId='b' * 32)
        with self.assertRaises(RuntimeError):
            self.backend.mutate('send', value)
        self.assertEqual(self.backend.request.call_count, 1)

    def test_subsequent_message_allowed_after_prior_turn_finishes(self):
        self.backend.mutate('send', self.value(session='session-1', text='查询节点'))
        self.backend.snapshot.return_value = {'agentState': 'done', 'messages': [
            {'ID': 'user-1', 'Source': 'user', 'Type': 'text'},
            {'ID': 'answer-1', 'Source': 'model', 'Type': 'text'}]}
        self.backend.mutate('send', dict(self.value(session='session-1', text='接着查UPF'), requestId='b' * 32))
        self.assertEqual(self.backend.request.call_count, 2)

    def test_old_done_state_with_new_user_message_is_still_pending(self):
        self.backend.mutate('send', self.value(session='session-1', text='查询节点'))
        self.backend.snapshot.return_value = {'agentState': 'done', 'messages': [
            {'ID': 'user-1', 'Source': 'user', 'Type': 'text'}]}
        with self.assertRaises(RuntimeError):
            self.backend.mutate('send', dict(self.value(session='session-1', text='接着查UPF'), requestId='b'*32))
        self.assertEqual(self.backend.request.call_count, 1)

    def test_request_id_content_conflict_is_rejected(self):
        self.backend.mutate('create', self.value())
        with self.assertRaises(ValueError):
            self.backend.mutate('send', self.value(session='session-1', text='different'))

    def test_previous_backend_instance_is_rejected(self):
        with self.assertRaises(RuntimeError):
            self.backend.mutate('create', dict(self.value(), instance='old'))
        self.backend.request.assert_not_called()

    def test_busy_session_rejects_message_and_delete(self):
        self.backend.snapshot.return_value = {'agentState': 'running'}
        for action, fields in [('send', {'text': 'test'}), ('delete', {})]:
            with self.assertRaises(RuntimeError):
                self.backend.mutate(action, self.value(session='session-1', **fields))
        self.backend.request.assert_not_called()

    def test_confirmation_bound_to_current_message_and_no_permanent_approval(self):
        self.backend.pending_messages['session-1'] = set()
        self.backend.snapshot.return_value = {'agentState': 'waiting-for-input', 'messages': [
            {'ID': 'choice-1', 'Source': 'agent', 'Type': 'user-choice-request'}]}
        for fields in [{'choice': 2, 'messageId': 'choice-1'}, {'choice': 1, 'messageId': 'old'}]:
            with self.assertRaises((RuntimeError, ValueError)):
                self.backend.mutate('choose', self.value(session='session-1', **fields))
        self.backend.mutate('choose', self.value(session='session-1', choice=3, messageId='choice-1'))
        self.backend.request.assert_called_once_with('/api/sessions/session-1/choose-option', {'choice': 3}, 'POST')
        with self.assertRaises(RuntimeError):
            self.backend.mutate('choose', dict(self.value(session='session-1', choice=1, messageId='choice-1'), requestId='b'*32))

    def test_invalid_session_extra_fields_and_non_object_rejected(self):
        for value in [[], self.value(session='../state', text='test'), self.value(command='kubectl delete')]:
            with self.assertRaises(ValueError):
                self.backend.mutate('send', value)
        self.backend.request.assert_not_called()

    def test_replay_cannot_start_agent(self):
        with self.assertRaises(RuntimeError):
            Backend(enabled=False).start()

    def test_settings_never_expose_key_or_kubeconfig_in_state(self):
        with patch.object(self.backend, 'settings', return_value={'api_key': 'private', 'kubeconfig': '/private/kube', 'model': 'test'}):
            value = json.dumps(self.backend.state())
        self.assertNotIn('private', value)
        self.assertNotIn('api_key', value)


class AgentHttpTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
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

    def test_local_assets_and_binary_not_served(self):
        for path in ['/agent.js', '/agent.css']:
            with urlopen(self.base + path) as response:
                self.assertEqual(response.status, 200)
        for path in ['/bin/kubectl-ai.exe', '/.work/cluster-dashboard/agent.local.json']:
            with self.assertRaises(HTTPError) as caught:
                urlopen(self.base + path)
            self.assertEqual(caught.exception.code, 404)

    def test_token_and_cross_site_validation(self):
        for headers in [{}, {'X-Agent-Token': self.store.agent.token, 'Sec-Fetch-Site': 'cross-site'},
                        {'X-Agent-Token': self.store.agent.token, 'Origin': 'https://outside.example'}]:
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(self.base + '/api/agent/start', data=b'{}', headers=headers))
            self.assertEqual(caught.exception.code, 403)

    def test_malformed_json_and_unknown_operation_rejected(self):
        for path, data, status in [('start', b'[]', 400), ('start', b'{', 400), ('execute', b'{}', 404)]:
            headers = {'X-Agent-Token': self.store.agent.token, 'Content-Type': 'application/json'}
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(self.base + '/api/agent/' + path, data=data, headers=headers))
            self.assertEqual(caught.exception.code, status)


if __name__ == '__main__':
    unittest.main()
