import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import provider_limit


def event(error, type_='session.error'):
    return json.dumps({'type': type_, 'properties': {'error': error}})


class ProviderLimitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        (self.work / 'tmp').mkdir()

    def write(self, name, *lines):
        path = self.work / 'tmp' / name
        path.write_text('\n'.join(lines) + '\n')
        return path

    def test_a_429_or_a_quota_message_is_a_limit(self):
        cases = [
            {'name': 'APIError', 'data': {'statusCode': 429, 'message': 'Too many requests'}},
            {'name': 'APIError', 'data': {'message': 'Usage limit reached for 5 hour.'}},
            {'name': 'APIError', 'data': {'message': 'Rate limit exceeded'}},
            {'name': 'APIError', 'data': {'message': 'You have run out of credits'}},
            {'name': 'APIError', 'data': {'message': 'OpenCode Go subscription required.'}},
        ]
        for error in cases:
            with self.subTest(error=error):
                path = self.write('last-phase-2-a.jsonl', event(error))
                self.assertTrue(provider_limit.is_limit(path))

    def test_an_ordinary_error_or_a_clean_transcript_is_not_a_limit(self):
        clean = self.write('last-phase-2-a.jsonl', event({'name': 'Error', 'data': {'message': 'bad prompt'}}))
        self.assertFalse(provider_limit.is_limit(clean))
        text = self.write('last-phase-2-b.jsonl', 'the model said "quota" while thinking',
                          event({'name': 'Error', 'data': {'message': 'tool failed'}}))
        self.assertFalse(provider_limit.is_limit(text))
        self.assertFalse(provider_limit.is_limit(None))

    def test_the_newest_transcript_for_that_phase_wins(self):
        older = self.write('last-phase-2-old.jsonl', event({'data': {'statusCode': 429}}))
        newer = self.write('last-phase-2-new.jsonl', event({'data': {'message': 'tool failed'}}))
        now = time.time()
        older.touch()
        newer.touch()
        Path(older).touch()
        import os
        os.utime(older, (now - 10, now - 10))
        os.utime(newer, (now, now))
        self.assertEqual(provider_limit.newest_transcript(self.work, '2'), newer)
        self.assertIsNone(provider_limit.newest_transcript(self.work, '3'))

    def test_the_cli_exit_code_matches_the_transcript(self):
        self.write('last-phase-1-a.jsonl', event({'data': {'statusCode': 429}}))
        script = Path(__file__).resolve().parents[1] / 'scripts' / 'provider_limit.py'
        import subprocess
        limit = subprocess.run([sys.executable, str(script), '--work', str(self.work), '--phase', '1'])
        self.assertEqual(limit.returncode, 0)
        other = subprocess.run([sys.executable, str(script), '--work', str(self.work), '--phase', '2'])
        self.assertEqual(other.returncode, 1)


if __name__ == '__main__':
    unittest.main()
