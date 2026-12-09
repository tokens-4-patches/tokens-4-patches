import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import spend


class SpendTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / 'opencode.db'
        self.work = (self.root / 'runs/owner-project').resolve()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT)')
            conn.execute('CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, data TEXT)')
            conn.execute('INSERT INTO session VALUES (?, ?)', ('session', str(self.work)))
            messages = [
                ('openrouter', 'vendor/model', 0.5, {
                    'total': 3000, 'input': 1000, 'output': 500, 'reasoning': 100,
                    'cache': {'read': 1400, 'write': 0},
                }),
                ('zai-coding-plan', 'glm-5.3-flash', 0, {
                    'total': 3000, 'input': 1000, 'output': 500, 'reasoning': 100,
                    'cache': {'read': 1400, 'write': 0},
                }),
                ('opencode-go', 'deepseek-v4.1-flash', 0, {
                    'total': 3000, 'input': 1000, 'output': 500, 'reasoning': 100,
                    'cache': {'read': 1400, 'write': 0},
                }),
                ('other', 'ignored', 99, {'total': 1, 'input': 1, 'output': 0, 'reasoning': 0,
                                          'cache': {'read': 0, 'write': 0}}),
            ]
            for index, (provider, model, cost, tokens) in enumerate(messages):
                conn.execute('INSERT INTO message VALUES (?, ?, ?)', (str(index), 'session', json.dumps({
                    'role': 'assistant', 'providerID': provider, 'modelID': model, 'cost': cost,
                    'tokens': tokens, 'time': {'created': 1796471364000 + index * 60000},
                    'secret': 'do not expose',
                })))
        self.workspaces = {str(self.work): 'owner/project'}

    def test_subscription_usage_is_estimated_from_tokens(self):
        usage = spend.project_usage(self.db, self.workspaces)
        # OpenRouter keeps its recorded cost. Z.AI's zero recorded cost falls
        # back to list prices when no plan is supplied. OpenCode Go has no
        # fallback without a plan, so it contributes tokens but no cost.
        self.assertAlmostEqual(usage['owner/project']['estimated_usd'], 0.504404)
        self.assertEqual(usage['owner/project']['tokens'], 9000)
        self.assertAlmostEqual(spend.project_spend(self.db, self.workspaces)['owner/project'], 0.504404)

    def test_a_subscription_uses_its_configured_price_and_token_allowance(self):
        billing = {
            'zai-coding-plan': {'monthly_price_usd': 10.0, 'monthly_tokens': 1_000_000},
            'opencode-go': {'monthly_price_usd': 12.0, 'monthly_tokens': 2_000_000},
        }
        usage = spend.project_usage(self.db, self.workspaces, billing)
        # 3000 * 10/1e6 + 3000 * 12/2e6 + the OpenRouter recorded cost.
        self.assertAlmostEqual(usage['owner/project']['estimated_usd'], 0.5 + 0.03 + 0.018)
        self.assertEqual(usage['owner/project']['tokens'], 9000)
        history = spend.usage_history({self.db: self.workspaces}, billing)
        self.assertAlmostEqual(history['totals']['estimated_usd'], 0.548)
        # The token counts stay the stable metric even when the formula changes.
        self.assertEqual(history['totals']['tokens'], 9000)

    def test_subscription_plans_allocate_their_fee_by_usage(self):
        billing = {
            'zai-coding-plan': {'plan': 'lite', 'monthly_price_usd': 18.0, 'weekly_credits': 10_000},
            'opencode-go': {'plan': 'go', 'monthly_price_usd': 10.0},
        }
        usage = spend.project_usage(self.db, self.workspaces, billing)
        # Z.AI: GLM-5.3-Flash credits = (1000*2.3 + 600*8 + 1400*0.56)/10000
        # at half price (the sample is a Saturday), against 10,000 weekly
        # credits and $18. Go: DeepSeek list value against the $100 allowance
        # and $10 plan fee. Plus the OpenRouter recorded cost.
        self.assertAlmostEqual(usage['owner/project']['estimated_usd'], 0.5002151646)
        self.assertEqual(usage['owner/project']['tokens'], 9000)

    def test_no_tracked_workspace_does_not_scan_the_usage_database(self):
        with patch('spend.sqlite3.connect', side_effect=AssertionError('must not query')):
            self.assertEqual(spend.project_usage(self.db, {}), {})

    def test_sessions_outside_the_workspace_are_not_attributed(self):
        other = (self.root / 'unrelated').resolve()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('INSERT INTO session VALUES (?, ?)', ('other', str(other)))
            conn.execute('INSERT INTO message VALUES (?, ?, ?)', ('unrelated', 'other', json.dumps({
                'role': 'assistant', 'providerID': 'openrouter', 'modelID': 'vendor/other',
                'cost': 500, 'tokens': {'total': 1, 'input': 1},
                'time': {'created': 1796471364000}, 'secret': 'do not expose',
            })))
        usage = spend.project_usage(self.db, self.workspaces)
        self.assertAlmostEqual(usage['owner/project']['estimated_usd'], 0.504404)
        self.assertEqual(usage['owner/project']['tokens'], 9000)

    def test_usage_history_has_models_and_tokens_without_paths_or_messages(self):
        history = spend.usage_history({self.db: self.workspaces})
        self.assertEqual(history['totals']['tokens'], 9000)
        self.assertAlmostEqual(history['totals']['estimated_usd'], 0.504404)
        self.assertEqual([model['id'] for model in history['models']],
                         ['opencode-go/deepseek-v4.1-flash', 'openrouter/vendor/model',
                          'zai-coding-plan/glm-5.3-flash'])
        self.assertEqual({model['entrypoint'] for model in history['models']},
                         {'openrouter', 'opencode-go', 'zai-coding-plan'})
        self.assertTrue(history['points'])
        self.assertEqual({point['model'] for point in history['points']},
                         {'openrouter/vendor/model', 'opencode-go/deepseek-v4.1-flash',
                          'zai-coding-plan/glm-5.3-flash'})
        rendered = json.dumps(history)
        self.assertNotIn(str(self.work), rendered)
        self.assertNotIn('do not expose', rendered)


if __name__ == '__main__':
    unittest.main()
