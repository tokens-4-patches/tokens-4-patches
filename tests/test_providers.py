import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import providers  # noqa: E402

OPENROUTER, ZAI = 'openrouter', 'zai-coding-plan'
KEYS = ('OPENROUTER_API_KEY', 'ZAI_API_KEY', 'ZHIPU_API_KEY')


def env(**values):
    """Isolate the key variables: the ones not given are blanked."""
    return patch.dict(os.environ, {name: '' for name in KEYS if name not in values} | values)


class ProvidersTest(unittest.TestCase):
    def setUp(self) -> None:
        # A key in the shell running the tests must not count as a configured provider.
        patcher = env()
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- split -------------------------------------------------------------

    def test_split_cuts_at_the_first_slash(self) -> None:
        self.assertEqual(providers.split('openrouter/vendor/model'), (OPENROUTER, 'vendor/model'))
        self.assertEqual(providers.split('zai-coding-plan/glm-5.4'), (ZAI, 'glm-5.4'))
        self.assertEqual(providers.split('vendor/model'), ('vendor', 'model'))
        self.assertEqual(providers.split('glm-5.4'), ('glm-5.4', ''))   # no slash: only a provider part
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

    def test_zai_ids_are_plain_names_or_vendor_models(self) -> None:
        for model_id in ('glm-5.4', 'vendor/model', 'g' * 200):
            with self.subTest(model_id=model_id):
                self.assertTrue(providers.valid_model(ZAI, model_id))
        for model_id in ('', 'glm 5.4', 'glm-5.4!', 'glm-5.4(', 'mödell', 'g' * 201, 'https://api.z.ai/x', 'a//b',
                         'glm-5.4\n'):
            with self.subTest(model_id=model_id):
                self.assertFalse(providers.valid_model(ZAI, model_id))

    def test_an_unknown_provider_accepts_no_model(self) -> None:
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
        zai, openrouter = providers.PROVIDERS[ZAI], providers.PROVIDERS[OPENROUTER]
        self.assertEqual(sorted(providers.PROVIDERS), [OPENROUTER, ZAI])
        self.assertEqual((zai.id, zai.label), (ZAI, 'Z.AI Coding Plan'))
        self.assertEqual((zai.secret_env, zai.key_env), ('ZAI_API_KEY', 'ZHIPU_API_KEY'))
        self.assertEqual((openrouter.id, openrouter.label), (OPENROUTER, 'OpenRouter'))
        self.assertEqual((openrouter.secret_env, openrouter.key_env), ('OPENROUTER_API_KEY', 'OPENROUTER_API_KEY'))

    # --- status ------------------------------------------------------------

    def test_status_lists_each_provider_and_never_a_key(self) -> None:
        with env():
            self.assertEqual([(item['id'], item['configured']) for item in providers.status()],
                             [(OPENROUTER, False), (ZAI, False)])
        secret = 'sk-test-SENTINEL-0f3a9c'
        with env(OPENROUTER_API_KEY=' ' + secret + ' ', ZAI_API_KEY=secret, ZHIPU_API_KEY=secret):
            status = providers.status()
            self.assertEqual([(item['id'], item['configured']) for item in status], [(OPENROUTER, True), (ZAI, True)])
            self.assertEqual([item['label'] for item in status], ['OpenRouter', 'Z.AI Coding Plan'])
            self.assertEqual([item['env'] for item in status], ['OPENROUTER_API_KEY', 'ZAI_API_KEY'])
            for item in status:
                with self.subTest(item=item):
                    self.assertEqual(sorted(item), ['configured', 'env', 'id', 'label'])
            self.assertNotIn(secret, json.dumps(status))
            self.assertNotIn(secret, repr(status))


if __name__ == '__main__':
    unittest.main()
