import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import providers  # noqa: E402

OPENROUTER, ZAI, GO = 'openrouter', 'zai-coding-plan', 'opencode-go'
KEYS = ('OPENROUTER_API_KEY', 'ZAI_API_KEY', 'ZHIPU_API_KEY', 'OPENCODE_API_KEY')


def env(**values):
    """Isolate the key variables: the ones not given are blanked."""
    return patch.dict(os.environ, {name: '' for name in KEYS if name not in values} | values)


class ProvidersTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'data'
        # A key in the shell running the tests must not count as configured.
        patcher = patch.dict(os.environ, {
            **{name: '' for name in KEYS},
            'XDG_CONFIG_HOME': str(Path(self.tmp.name) / 'config'),
            'T4P_DATA_ROOT': str(self.root),
            'T4P_STATE_DIR': '',
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- split -------------------------------------------------------------

    def test_split_cuts_at_the_first_slash(self) -> None:
        self.assertEqual(providers.split('openrouter/vendor/model'), (OPENROUTER, 'vendor/model'))
        self.assertEqual(providers.split('zai-coding-plan/glm-5.4'), (ZAI, 'glm-5.4'))
        self.assertEqual(providers.split('opencode-go/deepseek-v4.1-flash'), (GO, 'deepseek-v4.1-flash'))
        self.assertEqual(providers.split('vendor/model'), ('vendor', 'model'))
        self.assertEqual(providers.split('glm-5.4'), ('glm-5.4', ''))   # no slash: only an entrypoint part
        self.assertEqual(providers.split('openrouter/'), (OPENROUTER, ''))
        self.assertEqual(providers.split('/model'), ('', 'model'))

    def test_split_of_nothing_is_empty(self) -> None:
        for value in ('', None):
            with self.subTest(value=value):
                self.assertEqual(providers.split(value), ('', ''))

    # --- valid_model -------------------------------------------------------

    def test_openrouter_ids_need_an_author_and_a_model(self) -> None:
        for model_id in ('openrouter/auto', 'deepseek/deepseek-v4.1-flash-1017', 'author/model:free', 'author/model:batch',
                         'a@b/c.d_e~f+g-h', 'a/' + 'b' * 198):   # 200 characters still pass
            with self.subTest(model_id=model_id):
                self.assertTrue(providers.valid_model(OPENROUTER, model_id))
        for model_id in ('', 'glm-5.4', 'auto', 'author/model:', 'a/b/c', 'a//b', '/model', 'author/',
                         'https://example.com/x', 'a/' + 'b' * 201, 'author/my model', 'author/model!', 'author/(model)',
                         'author/mödell', 'author/model\n'):
            with self.subTest(model_id=model_id):
                self.assertFalse(providers.valid_model(OPENROUTER, model_id))

    def test_plain_ids_are_names_or_vendor_models(self) -> None:
        for provider_id in (ZAI, GO):
            for model_id in ('glm-5.4', 'vendor/model', 'deepseek-v4.1-flash', 'g' * 200):
                with self.subTest(provider=provider_id, model_id=model_id):
                    self.assertTrue(providers.valid_model(provider_id, model_id))
            for model_id in ('', 'glm 5.4', 'glm-5.4!', 'glm-5.4(', 'mödell', 'g' * 201, 'https://api.z.ai/x', 'a//b',
                             'glm-5.4\n'):
                with self.subTest(provider=provider_id, model_id=model_id):
                    self.assertFalse(providers.valid_model(provider_id, model_id))

    def test_an_unknown_entrypoint_accepts_no_model(self) -> None:
        for provider_id in ('nope', '', OPENROUTER.upper()):
            with self.subTest(provider_id=provider_id):
                self.assertFalse(providers.valid_model(provider_id, 'glm-5.4'))

    # --- provider_of -------------------------------------------------------

    def test_provider_of_a_model_string(self) -> None:
        self.assertEqual(providers.provider_of('openrouter/deepseek/deepseek-v4.1-flash-1017'), OPENROUTER)
        self.assertEqual(providers.provider_of('openrouter/vendor/model:free'), OPENROUTER)
        self.assertEqual(providers.provider_of('openrouter/openrouter/auto'), OPENROUTER)
        self.assertEqual(providers.provider_of('zai-coding-plan/glm-5.4'), ZAI)
        self.assertEqual(providers.provider_of('zai-coding-plan/vendor/model'), ZAI)
        self.assertEqual(providers.provider_of('opencode-go/deepseek-v4.1-flash'), GO)
        # ``auto`` is a real OpenRouter slug, not an ``author/model`` id.
        for value in ('openrouter/auto', 'openrouter/a/b/c', 'zai-coding-plan/', 'nope/glm-5.4', 'glm-5.4', '', None):
            with self.subTest(value=value):
                self.assertEqual(providers.provider_of(value), '')

    # --- keys --------------------------------------------------------------

    def test_key_prefers_the_secret_env_and_falls_back_to_the_opencode_env(self) -> None:
        zai = providers.PROVIDERS[ZAI]
        with env():
            self.assertEqual(providers.key(zai), '')
            self.assertFalse(providers.configured(zai))
        with env(ZHIPU_API_KEY=' opencode-key \n'):
            self.assertEqual(providers.key(zai), 'opencode-key')
            self.assertTrue(providers.configured(zai))
        with env(ZAI_API_KEY='  documented-key  ', ZHIPU_API_KEY='opencode-key'):
            self.assertEqual(providers.key(zai), 'documented-key')
        with env(ZAI_API_KEY='   ', ZHIPU_API_KEY='opencode-key'):  # a blank documented name does not hide the other
            self.assertEqual(providers.key(zai), 'opencode-key')
        with env(ZAI_API_KEY='zai-key'):
            self.assertTrue(providers.configured(providers.PROVIDERS[ZAI]))
            self.assertFalse(providers.configured(providers.PROVIDERS[OPENROUTER]))   # keys are not shared

    def test_provider_wiring(self) -> None:
        zai, openrouter, go = (providers.PROVIDERS[name] for name in (ZAI, OPENROUTER, GO))
        self.assertEqual(sorted(providers.PROVIDERS), [GO, OPENROUTER, ZAI])
        self.assertEqual((zai.id, zai.label), (ZAI, 'Z.AI Coding Plan'))
        self.assertEqual((zai.secret_env, zai.key_env), ('ZAI_API_KEY', 'ZHIPU_API_KEY'))
        self.assertEqual((openrouter.id, openrouter.label), (OPENROUTER, 'OpenRouter'))
        self.assertEqual((openrouter.secret_env, openrouter.key_env), ('OPENROUTER_API_KEY', 'OPENROUTER_API_KEY'))
        self.assertEqual((go.id, go.label), (GO, 'OpenCode Go'))
        self.assertEqual((go.secret_env, go.key_env), ('OPENCODE_API_KEY', 'OPENCODE_API_KEY'))

    def test_a_key_saved_in_the_database_is_a_fallback_behind_the_environment(self) -> None:
        openrouter = providers.PROVIDERS[OPENROUTER]
        secret = 'sk-or-v1-0123456789abcdef'
        self.assertEqual(providers.key(openrouter, self.root), '')
        providers.store(self.root, OPENROUTER, secret)
        self.assertEqual(providers.key(openrouter, self.root), secret)
        self.assertEqual(providers.source(openrouter, self.root), 'database')
        with env(OPENROUTER_API_KEY='environment-key'):
            self.assertEqual(providers.key(openrouter, self.root), 'environment-key')
            self.assertEqual(providers.source(openrouter, self.root), 'environment')
        providers.store(self.root, OPENROUTER, None)
        self.assertEqual(providers.key(openrouter, self.root), '')

    def test_status_lists_each_entrypoint_and_never_a_key(self) -> None:
        with env():
            self.assertEqual([(item['id'], item['configured']) for item in providers.status(self.root)],
                             [(OPENROUTER, False), (ZAI, False), (GO, False)])
        secret = 'sk-test-SENTINEL-0f3a9c'
        with env(OPENROUTER_API_KEY=' ' + secret + ' ', ZAI_API_KEY=secret, ZHIPU_API_KEY=secret):
            status = providers.status(self.root)
            self.assertEqual([(item['id'], item['configured']) for item in status],
                             [(OPENROUTER, True), (ZAI, True), (GO, False)])
            self.assertEqual([item['label'] for item in status], ['OpenRouter', 'Z.AI Coding Plan', 'OpenCode Go'])
            self.assertEqual([item['env'] for item in status], ['OPENROUTER_API_KEY', 'ZAI_API_KEY', 'OPENCODE_API_KEY'])
            self.assertEqual([item['source'] for item in status], ['environment', 'environment', 'missing'])
            for item in status:
                with self.subTest(item=item):
                    self.assertEqual(sorted(item), ['configured', 'env', 'id', 'label', 'preview', 'source'])
            self.assertNotIn(secret, json.dumps(status))
            self.assertNotIn(secret, repr(status))
        providers.store(self.root, GO, secret)
        saved = next(item for item in providers.status(self.root) if item['id'] == GO)
        self.assertEqual((saved['source'], saved['configured']), ('database', True))
        self.assertEqual(saved['preview'], '••••' + secret[-4:])
        self.assertNotIn(secret, json.dumps(saved))

    def test_subscription_billing_uses_published_plans_and_saved_overrides(self) -> None:
        billing = providers.billing(self.root)
        self.assertEqual(sorted(billing), [GO, ZAI])
        self.assertEqual((billing[GO]['plan'], billing[GO]['monthly_price_usd']), ('go', 10.0))
        self.assertEqual((billing[ZAI]['plan'], billing[ZAI]['monthly_price_usd'],
                          billing[ZAI]['weekly_credits']), ('lite', 18.0, 10_000))

        providers.store_billing(self.root, GO, 'plus')
        self.assertEqual((providers.billing(self.root)[GO]['plan'],
                          providers.billing(self.root)[GO]['monthly_price_usd']), ('plus', 40.0))
        providers.store_billing(self.root, ZAI, 'pro', 70.0)
        billing = providers.billing(self.root)
        self.assertEqual((billing[ZAI]['plan'], billing[ZAI]['monthly_price_usd']), ('pro', 70.0))

        providers.store_billing(self.root, GO, None)
        self.assertEqual(providers.billing(self.root)[GO]['plan'], 'go')
        for args in ((None, 'nope'), ('bad',), ('go', 1_000_001)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                providers.store_billing(self.root, GO, *args)
        with self.assertRaises(ValueError):
            providers.store_billing(self.root, OPENROUTER, 'go')
        with self.assertRaises(ValueError):
            providers.store_billing(self.root, 'nope', 'go')

    def test_the_zai_usage_api_supplies_the_plan_when_none_is_saved(self) -> None:
        state = self.root / 'state'
        state.mkdir(parents=True)
        (state / 'zai-usage.json').write_text(json.dumps({
            'source': 'live', 'plan': {'level': 'pro'}, 'limits': {},
            'updated_at': 1, 'attempted_at': 1,
        }))
        billing = providers.billing(self.root)
        self.assertEqual((billing[ZAI]['plan'], billing[ZAI]['monthly_price_usd'],
                          billing[ZAI]['detected_plan']), ('pro', 80.0, 'pro'))
        providers.store_billing(self.root, ZAI, 'lite')
        self.assertEqual(providers.billing(self.root)[ZAI]['plan'], 'lite')

    def test_shell_exports_only_saved_keys_that_the_environment_lacks(self) -> None:
        secret = 'oc_sk_test_0123456789'
        providers.store(self.root, GO, secret)
        with env():
            self.assertIn(f"export OPENCODE_API_KEY={secret}", providers.shell_exports(self.root))
        with env(OPENCODE_API_KEY='environment-wins'):
            self.assertNotIn(secret, providers.shell_exports(self.root))

    def test_the_env_file_is_a_source_but_not_loaded_by_the_dashboard(self) -> None:
        config = Path(self.tmp.name) / 'config' / 'tokens-4-patches'
        config.mkdir(parents=True)
        (config / '.env').write_text('OPENROUTER_API_KEY="sk-or-file-key"\n')
        with env():
            self.assertEqual(providers.environment_key(providers.PROVIDERS[OPENROUTER]), '')
            self.assertEqual(providers.key(providers.PROVIDERS[OPENROUTER], self.root), '')
            self.assertEqual(providers.source(providers.PROVIDERS[OPENROUTER], self.root), 'environment')


if __name__ == '__main__':
    unittest.main()
