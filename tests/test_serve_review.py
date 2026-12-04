import http.client
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from serve_review import make_server
import github_credential
import model_config
import review_submission
from serve_status import public_status


class FindingsReviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'sample #?.sqlite3'
        self.server = make_server(self.db, port=0, review_host='desk.example.ts.net:8443')
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method='GET', route='/', headers=None, body=None):
        with closing(http.client.HTTPConnection(*self.server.server_address, timeout=3)) as client:
            client.request(method, route, headers=headers or {}, body=body)
            response = client.getresponse()
            return response.status, response.headers, response.read().decode()

    def test_summary_exposes_only_known_labels_and_counts(self):
        marker = 'private-fixture-sentinel'
        with closing(sqlite3.connect(self.db)) as db:
            for table in ('reviews', 'submissions', 'private_patches'):
                db.execute(f'CREATE TABLE {table} (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)')
            for row_id, status in enumerate(('submitted', 'submitted', marker)):
                db.execute('INSERT INTO submissions VALUES (?, ?)',
                           (f'{marker}{row_id}', json.dumps({'status': status, 'note': marker})))
            db.execute('INSERT INTO reviews VALUES (?, ?)', (marker + '0', '{"status":"irrelevant"}'))
            db.execute('INSERT INTO reviews VALUES (?, ?)', (marker + '1', 'invalid JSON'))
            db.execute('INSERT INTO private_patches VALUES (?, ?)', (marker, marker))
            db.commit()
        original = self.db.read_bytes()
        status, _, page = self.request()
        self.assertEqual(status, 200)
        self.assertIn('Submitted</th><td>2', page)
        self.assertIn('Irrelevant</th><td>1', page)
        self.assertEqual(page.count('Other or unknown</th><td>1'), 2)
        self.assertNotIn(marker, page)
        self.assertEqual(self.db.read_bytes(), original)
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])

    def test_empty_state_does_not_create_database(self):
        self.assertEqual(self.server.server_address[0], '127.0.0.1')
        status, _, page = self.request()
        self.assertEqual(status, 200)
        self.assertIn('No review records', page)
        self.assertFalse(self.db.exists())
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('CREATE TABLE reviews (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)')
        self.assertIn('No review records', self.request()[2])

    def test_reads_committed_rows_from_live_wal(self):
        with closing(sqlite3.connect(self.db)) as writer:
            writer.execute('PRAGMA journal_mode=WAL')
            writer.execute('CREATE TABLE reviews (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)')
            writer.execute('INSERT INTO reviews VALUES (?, ?)', ('example', '{"status":"irrelevant"}'))
            writer.commit()
            status, _, page = self.request()
            self.assertEqual(status, 200)
            self.assertIn('Irrelevant</th><td>1', page)

    def test_routes_and_methods(self):
        self.assertEqual(self.request('GET', headers={'Host': 'nonlocal.invalid'})[0], 403)
        private_host = {'Host': 'desk.example.ts.net:8443'}
        status, _, page = self.request('GET', '/findings.html', private_host)
        self.assertEqual(status, 200)
        self.assertEqual(page, self.request()[2])
        self.assertEqual(self.request('GET', '/review.css', private_host)[0], 200)
        self.assertEqual(self.request('GET', '/findings.html', {'Host': 'desk.example.ts.net'})[0], 403)
        self.assertEqual(self.request('GET', '/review.css')[0], 200)
        self.assertEqual(self.request('HEAD')[2], '')
        for route in ('/../scripts/serve_review.py', '/findings.sqlite3', '/api/findings'):
            self.assertEqual(self.request('GET', route)[0], 404)
        for method in ('POST', 'PUT', 'DELETE'):
            self.assertEqual(self.request(method)[0], 501)
        self.assertFalse(self.db.exists())

    def test_unreadable_snapshot_has_generic_error(self):
        self.db.write_bytes(b'private-fixture-sentinel')
        status, _, page = self.request()
        self.assertEqual(status, 503)
        self.assertNotIn(str(self.db), page)
        self.assertNotIn('private-fixture-sentinel', page)

    def test_private_desk_indexes_findings_and_persists_only_authorized_changes(self):
        root = self.db.parent
        self.enterContext(patch.dict('os.environ', XDG_CONFIG_HOME=str(root), GITHUB_TOKEN='fixture-environment'))
        work = root / 'runs/project'
        directory = work / 'itemdb/findings/PENDING'
        directory.mkdir(parents=True)
        (work / 'meta.json').write_text('{"repo":"owner/project"}')
        (directory / 'CC-01-example.md').write_text('---\ntitle: Private example\n---\n## Summary\nReview this record.\n')
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('owner/project\n')
        admin = make_server(self.db, port=0, data_root=root, token='test-key')
        thread = threading.Thread(target=admin.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(admin.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(admin.shutdown)
        self.server = admin
        headers = {'X-Admin-Token': 'test-key', 'Content-Type': 'application/json'}
        self.assertIn('<h1>Admin dashboard</h1>', self.request()[2])
        self.assertIn('<h1>Findings</h1>', self.request(route='/findings.html')[2])
        self.assertEqual(self.request(route='/api/inventory')[0], 401)
        def inventory():
            return json.loads(self.request(route='/api/inventory', headers=headers)[2])
        self.assertEqual(inventory()['findings'][0]['summary'], 'Review this record.')
        decision = json.dumps({'repo': 'owner/project', 'id': 'CC-01', 'decision': 'irrelevant'})
        self.assertEqual(self.request('POST', '/api/review', body=decision)[0], 401)
        self.assertEqual(self.request('POST', '/api/review', headers, decision)[0], 200)
        self.assertEqual(inventory()['findings'][0]['review'], 'irrelevant')
        self.assertEqual(self.request('POST', '/api/review', headers, decision.replace('irrelevant','open'))[0], 200)
        self.assertEqual(inventory()['findings'][0]['review'], 'open')
        self.assertEqual(self.request('POST', '/api/visibility', headers, '{"repo":"owner/project","public":false}')[0], 200)
        self.assertEqual(inventory()['projects'][0]['visibility'], 'Private')
        secret = 'fixture-dashboard-token'
        body = json.dumps({'token': secret})
        self.assertEqual(self.request('POST', '/api/github-token', body=body)[0], 401)
        self.assertEqual(self.request('POST', '/api/github-token', headers, body)[0], 200)
        self.assertEqual(github_credential.worker_token(), secret)
        self.assertEqual(github_credential.path().stat().st_mode & 0o777, 0o600)
        self.assertTrue(inventory()['github_token_saved'])
        self.assertEqual(inventory()['github_token_preview'], '••••oken')
        self.assertNotIn(secret, json.dumps(inventory()))
        self.assertEqual(self.request('POST', '/api/github-token', headers, '{"token":null}')[0], 200)
        self.assertEqual(github_credential.worker_token(), 'fixture-environment')

        def post(path, **body):
            return self.request('POST', path, headers, json.dumps(body))[0]
        config = root / 'config/repos.txt'
        self.assertEqual(post('/api/targets', repo='https://github.com/acme/new.git', action='add'), 200)
        self.assertEqual(post('/api/targets', repo='Acme/New', action='add'), 200)
        self.assertEqual(config.read_text().count('acme/new'), 1)
        self.assertNotIn('acme/new', public_status(root/'runs', self.db, config)['pool'])
        self.assertEqual(post('/api/patch-model', repo=None, model='vendor/default'), 200)
        self.assertEqual(post('/api/patch-model', repo='acme/new', model='vendor/custom'), 200)
        self.assertEqual(model_config.patch_model('Acme/New', None), 'vendor/custom')
        self.assertEqual(model_config.patch_model('acme/new', 'vendor/cli'), 'vendor/cli')
        self.assertEqual(post('/api/patch-model', repo='acme/new', model=''), 200)
        self.assertEqual(model_config.patch_model('acme/new', None), 'vendor/default')
        self.assertEqual(post('/api/targets', repo='acme/new', action='remove'), 200)
        self.assertNotIn('acme/new', config.read_text())
        self.assertEqual(next(p['visibility'] for p in inventory()['projects'] if p['repo']=='acme/new'), 'Unlisted')

    def test_reviewed_submission_reserves_once_and_reconciles_ambiguous_response(self):
        root = self.db.parent
        (root/'config').mkdir()
        (root/'config/repos.txt').write_text('example/project\n')
        work = root/'runs/project'
        finding = work/'itemdb/findings/CONFIRMED/CC-01-test.md'
        finding.parent.mkdir(parents=True)
        (work/'meta.json').write_text('{"repo":"example/project"}')
        evidence = work/'itemdb/evidence/CC-01/check.txt'
        evidence.parent.mkdir(parents=True)
        evidence.write_text('fixture')
        finding.write_text('---\nid: CC-01\nstatus: CONFIRMED\nconfidence: CONFIRMED\ntitle: Test record\n---\n## Summary\nTest summary\n')
        args = dict(repo='example/project', id='CC-01', mode='report')
        def handle(action, **extra):
            return review_submission.handle(root, self.db, action, {**args, **extra})
        preview = handle('preview')
        with patch.object(github_credential, 'worker_token', return_value='fixture'), patch.object(review_submission, 'github', side_effect=TimeoutError) as send:
            with self.assertRaises(review_submission.ReviewError):
                handle('send', digest='not-reviewed')
            self.assertEqual(handle('send', digest=preview['digest'])['status'], 'uncertain')
            with self.assertRaises(review_submission.ReviewError):
                handle('send', digest=preview['digest'])
            send.assert_called_once()
            handle('reconcile', advisory='GHSA-2345-6789-cfgh')
            with self.assertRaises(review_submission.ReviewError):
                handle('preview')


if __name__ == '__main__':
    unittest.main()
