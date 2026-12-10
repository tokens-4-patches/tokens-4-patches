import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import context_services
import relations


class Result:
    def __init__(self, returncode=0, stdout='', stderr=''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class ContextServicesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name) / 'runs/acme-web'
        (self.work / 'context/acme/api').mkdir(parents=True)
        (self.work / 'itemdb/notes').mkdir(parents=True)
        self.calls = []

    def index(self, runtime, mode='image'):
        (self.work / 'context/index.json').write_text(json.dumps({
            'target': 'acme/web',
            'repos': [{
                'repo': 'acme/api',
                'commit': 'abc1234',
                'kind': 'runtime-backend',
                'direction': 'outbound',
                'validation': 'compose',
                'edge': {
                    'from': 'acme/web', 'to': 'acme/api', 'kind': 'runtime-backend',
                    'direction': 'outbound', 'validation': 'compose', 'surfaces': [],
                    'runtime': runtime,
                },
            }],
        }))

    def fake(self, args, check=False, cwd=None, timeout=180):
        self.calls.append(list(args))
        if args[:2] == ['network', 'inspect']:
            return Result(1)
        if args[:1] == ['ps'] and any('t4p.context=1' in str(item) for item in args):
            return Result(0, '')
        if args[:1] == ['ps']:
            return Result(0, 'primary-container\n')
        if args[:1] == ['port']:
            return Result(0, '127.0.0.1:49153\n')
        if args[:1] == ['inspect']:
            return Result(0, '/ctx-acme-api\n')
        if args[:1] == ['compose'] and 'ps' in args:
            return Result(0, 'compose-container\n')
        if args[:1] == ['compose'] and 'port' in args:
            return Result(0, '0.0.0.0:32768\n')
        return Result(0)

    def test_image_service_is_started_on_a_shared_network(self):
        self.index({'mode': 'image', 'image': 'ghcr.io/acme/api:1', 'port': 8080, 'env': {}})
        with patch.object(context_services, '_docker', side_effect=self.fake):
            result = context_services.start(self.work, 'codecome-acme-web', 'acme/web', timeout=0)
        self.assertEqual(result['network'], 't4p-ctx-codecome-acme-web')
        self.assertEqual(result['failures'], [])
        self.assertEqual(result['services'][0]['url'], 'http://ctx-acme-api:8080')
        self.assertEqual(result['services'][0]['host_url'], 'http://127.0.0.1:49153')
        self.assertTrue(any(call[:2] == ['network', 'connect'] for call in self.calls))
        self.assertTrue(any(call[:1] == ['run'] for call in self.calls))
        saved = json.loads((self.work / 'context/services.json').read_text())
        self.assertEqual(saved['services'][0]['repo'], 'acme/api')
        note = (self.work / 'itemdb/notes/related-repositories.md').read_text()
        self.assertIn('Runtime service', note)
        self.assertIn('http://ctx-acme-api:8080', note)

    def test_compose_service_is_started_and_connected(self):
        (self.work / 'context/acme/api/docker-compose.yml').write_text('services:\n  api:\n    image: x\n')
        self.index({'mode': 'compose', 'file': 'docker-compose.yml', 'service': 'api',
                    'port': 8080, 'build': False}, mode='compose')
        with patch.object(context_services, '_docker', side_effect=self.fake):
            result = context_services.start(self.work, 'codecome-acme-web', 'acme/web', timeout=0)
        self.assertEqual(result['failures'], [])
        self.assertEqual(result['services'][0]['url'], 'http://ctx-acme-api:8080')
        self.assertEqual(result['services'][0]['host_url'], 'http://127.0.0.1:32768')
        self.assertTrue(any(call[:1] == ['compose'] and 'up' in call for call in self.calls))
        self.assertTrue(any(call[:2] == ['network', 'connect'] for call in self.calls))

    def test_stop_removes_services_and_the_runtime_note(self):
        self.index({'mode': 'image', 'image': 'ghcr.io/acme/api:1', 'port': 8080, 'env': {}})
        with patch.object(context_services, '_docker', side_effect=self.fake):
            context_services.start(self.work, 'codecome-acme-web', 'acme/web', timeout=0)
            self.calls.clear()
            result = context_services.stop(self.work)
        self.assertEqual(result['stopped'], ['acme/api'])
        self.assertTrue(any(call[:1] == ['rm'] for call in self.calls))
        self.assertFalse((self.work / 'context/services.json').exists())
        note = (self.work / 'itemdb/notes/related-repositories.md').read_text()
        self.assertNotIn('Runtime service', note)

    def test_no_runtime_edges_does_not_create_a_network(self):
        (self.work / 'context/index.json').write_text(json.dumps({
            'target': 'acme/web',
            'repos': [{'repo': 'acme/api', 'commit': 'abc', 'kind': 'runtime-backend',
                       'direction': 'outbound', 'validation': 'static', 'edge': {}}],
        }))
        with patch.object(context_services, '_docker', side_effect=self.fake):
            result = context_services.start(self.work, 'codecome-acme-web', 'acme/web')
        self.assertEqual(result['services'], [])
        self.assertFalse(any(call[:2] == ['network', 'create'] for call in self.calls))


if __name__ == '__main__':
    unittest.main()
