import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import opencode_go_usage  # noqa: E402

USAGE = {'usage': {
    'rolling': {'status': 'ok', 'percent': 30, 'resetsAt': '2026-11-21T15:00:00.000Z'},
    'weekly': {'status': 'rate-limited', 'percent': 100, 'resetsAt': '2026-11-23T00:00:00.000Z'},
    'monthly': {'status': 'ok', 'percent': 50.5, 'resetsAt': '2026-12-01T00:00:00.000Z'},
}}


class OpenCodeGoUsageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_normalizes_the_three_shared_meters(self):
        result = opencode_go_usage.normalize(USAGE)
        self.assertEqual(sorted(result['limits']), ['five_hour', 'monthly', 'weekly'])
        self.assertEqual(result['limits']['five_hour'], {
            'name': 'five_hour', 'label': '5-hour limit', 'status': 'ok',
            'percentage': 30.0, 'reset': '2026-11-21T15:00:00.000Z'})
        self.assertEqual(result['limits']['weekly']['status'], 'rate-limited')
        self.assertEqual(result['limits']['monthly']['percentage'], 50.5)

    def test_rejects_unexpected_payloads(self):
        for payload in (None, [], {}, {'usage': None}, {'usage': {}}):
            with self.subTest(payload=payload), self.assertRaises(opencode_go_usage.UsageError):
                opencode_go_usage.normalize(payload)

    def test_refresh_without_a_key_records_the_configuration_state(self):
        snapshot = opencode_go_usage.refresh(self.root, key='')
        self.assertEqual((snapshot['source'], snapshot['configured']), ('unavailable', False))
        self.assertIn('No OpenCode Go API key', snapshot['error'])
        self.assertTrue(opencode_go_usage.cache_path(self.root).exists())

    def test_refresh_fetches_and_caches_through_the_provider_key(self):
        with patch.object(opencode_go_usage, '_fetch', return_value=opencode_go_usage.normalize(USAGE)) as fetch:
            snapshot = opencode_go_usage.refresh(self.root, key='oc_sk_test')
        fetch.assert_called_once_with('oc_sk_test')
        self.assertEqual((snapshot['source'], snapshot['configured']), ('live', True))
        self.assertEqual(snapshot['limits']['weekly']['percentage'], 100.0)
        saved = json.loads(opencode_go_usage.cache_path(self.root).read_text())
        self.assertNotIn('oc_sk_test', json.dumps(saved))

    def test_a_failure_keeps_the_last_good_sample(self):
        with patch.object(opencode_go_usage, '_fetch', return_value=opencode_go_usage.normalize(USAGE)):
            opencode_go_usage.refresh(self.root, key='oc_sk_test')
        with patch.object(opencode_go_usage, '_fetch', side_effect=opencode_go_usage.UsageError('nope')):
            snapshot = opencode_go_usage.refresh(self.root, key='oc_sk_test')
        self.assertEqual((snapshot['source'], snapshot['error']), ('live', 'nope'))
        self.assertEqual(snapshot['limits']['five_hour']['percentage'], 30.0)


if __name__ == '__main__':
    unittest.main()
