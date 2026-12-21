import json
import os
import sys
import tempfile
import threading
import unittest
import http.client
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))

import model_config  # noqa: E402
import providers  # noqa: E402
from serve_review import make_server  # noqa: E402

OPENROUTER, ZAI, GO = 'openrouter', 'zai-coding-plan', 'opencode-go'


class ModelPolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'data'
        (self.root / 'config').mkdir(parents=True)
        self.config = self.root / 'config/model.txt'
        self.policy = self.root / 'config/model-policy.json'
        self.env = patch.dict(os.environ, {
            'T4P_DATA_ROOT': str(self.root), 'T4P_STATE_DIR': '',
            'XDG_CONFIG_HOME': str(Path(self.tmp.name) / 'config'),
            'OPENROUTER_API_KEY': 'router-key', 'ZAI_API_KEY': 'zai-key',
            'OPENCODE_API_KEY': 'go-key',
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_absent_policy_allows_every_entrypoint(self):
        policy = model_config.load_policy(self.root)
        self.assertEqual(policy['allowed_providers'], [OPENROUTER, ZAI, GO])
        self.assertEqual(policy['fallback_models'], [])
        self.assertEqual(model_config.resolve_chain([], root=self.root),
                         ['openrouter/deepseek/deepseek-v4.1-flash-1017'])

    def test_saving_only_subscription_entrypoints_and_a_fallback(self):
        saved = model_config.save_policy(self.root, [GO, ZAI], [f'{GO}/deepseek-v4.1-flash'])
        self.assertEqual(saved['allowed_providers'], [ZAI, GO])
        self.assertEqual(saved['fallback_models'], [f'{GO}/deepseek-v4.1-flash'])
        self.assertEqual({item['id']: (item['allowed'], item['subscription'], item['pay_as_you_go'])
                          for item in saved['providers']},
                         {OPENROUTER: (False, False, True), ZAI: (True, True, False), GO: (True, True, False)})
        stored = json.loads(self.policy.read_text())
        self.assertEqual(stored, {'allowed_providers': [ZAI, GO],
                                  'fallback_models': [f'{GO}/deepseek-v4.1-flash']})

    def test_resolution_drops_openrouter_and_uses_only_allowed_subscription_fallback(self):
        model_config.save_policy(self.root, [ZAI, GO],
                                 [f'{GO}/deepseek-v4.1-flash', f'{ZAI}/glm-5.4'])
        self.assertEqual(
            model_config.resolve_chain([f'{OPENROUTER}/vendor/x', f'{ZAI}/glm-5.4'], root=self.root),
            [f'{ZAI}/glm-5.4', f'{GO}/deepseek-v4.1-flash'])
        self.assertEqual(
            model_config.resolve_chain([f'{ZAI}/glm-5.4', f'{OPENROUTER}/vendor/x'], root=self.root),
            [f'{ZAI}/glm-5.4', f'{GO}/deepseek-v4.1-flash'])

    def test_empty_allowed_set_fails_closed_instead_of_using_the_openrouter_default(self):
        model_config.save_policy(self.root, [], [])
        with self.assertRaises(model_config.ModelPolicyError):
            model_config.resolve_chain([], root=self.root)
        self.assertEqual(model_config.resolve_chain([], root=self.root, allow_empty=True), [])

    def test_openrouter_can_never_be_saved_as_a_fallback(self):
        with self.assertRaises(model_config.ModelPolicyError):
            model_config.save_policy(self.root, [ZAI, GO, OPENROUTER], [f'{OPENROUTER}/vendor/x'])
        model_config.save_policy(self.root, [ZAI, GO], [])
        with self.assertRaises(model_config.ModelPolicyError):
            model_config.check_chain_allowed([f'{ZAI}/glm-5.4', f'{OPENROUTER}/vendor/x'], root=self.root)

    def test_saving_a_disabled_entrypoint_is_rejected(self):
        model_config.save_policy(self.root, [ZAI, GO], [])
        with self.assertRaises(model_config.ModelPolicyError):
            model_config.save(self.config, f'{OPENROUTER}/vendor/x', root=self.root)
        self.assertFalse(self.config.exists())
        model_config.save(self.config, [f'{ZAI}/glm-5.4', f'{GO}/deepseek-v4.1-flash'], root=self.root)
        self.assertEqual(model_config.load_chain(self.config),
                         [f'{ZAI}/glm-5.4', f'{GO}/deepseek-v4.1-flash'])

    def test_patch_model_chain_uses_the_policy_fallback(self):
        self.config.write_text(f'{OPENROUTER}/vendor/x\n')
        model_config.save_policy(self.root, [ZAI, GO], [f'{ZAI}/glm-5.4', f'{GO}/deepseek-v4.1-flash'])
        self.assertEqual(model_config.patch_models('acme/web'),
                         [f'{ZAI}/glm-5.4', f'{GO}/deepseek-v4.1-flash'])
        self.assertEqual(model_config.patch_model('acme/web', None), f'{ZAI}/glm-5.4')
        with self.assertRaises(model_config.ModelPolicyError):
            model_config.patch_models('acme/web', f'{OPENROUTER}/vendor/cli')

    def test_only_subscription_entrypoints_are_subscriptions(self):
        self.assertTrue(providers.is_paid(OPENROUTER))
        self.assertFalse(providers.is_subscription(OPENROUTER))
        for provider_id in (ZAI, GO):
            self.assertTrue(providers.is_subscription(provider_id))
            self.assertFalse(providers.is_paid(provider_id))

    def test_dashboard_policy_route_and_inventory_round_trip(self):
        (self.root / 'config/repos.txt').write_text('owner/project\n')
        server = make_server(self.root / 'state/findings.sqlite3', port=0, data_root=self.root, token='test-key')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        headers = {'X-Admin-Token': 'test-key', 'Content-Type': 'application/json'}

        def request(method, route, body=None):
            with closing(http.client.HTTPConnection(*server.server_address, timeout=3)) as client:
                client.request(method, route, headers=headers,
                               body=json.dumps(body) if body is not None else None)
                response = client.getresponse()
                return response.status, response.read().decode()

        status, body = request('POST', '/api/model-policy', {
            'allowed_providers': [ZAI, GO],
            'fallback_models': [f'{GO}/deepseek-v4.1-flash'],
        })
        self.assertEqual(status, 200, body)
        status, body = request('GET', '/api/inventory')
        self.assertEqual(status, 200, body)
        policy = json.loads(body)['model_policy']
        self.assertEqual(policy['allowed_providers'], [ZAI, GO])
        self.assertEqual(policy['fallback_models'], [f'{GO}/deepseek-v4.1-flash'])
        self.assertFalse(next(item for item in policy['providers'] if item['id'] == OPENROUTER)['allowed'])
        status, _ = request('POST', '/api/scan-model', {'model': f'{OPENROUTER}/vendor/x'})
        self.assertEqual(status, 400)
        self.assertFalse((self.root / 'config/model.txt').exists())
        status, _ = request('POST', '/api/model-policy', {
            'allowed_providers': [ZAI, GO, OPENROUTER],
            'fallback_models': [f'{OPENROUTER}/vendor/x'],
        })
        self.assertEqual(status, 400)


if __name__ == '__main__':
    unittest.main()
