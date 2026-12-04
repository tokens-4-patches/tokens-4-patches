import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from scripts.serve_review import make_server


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

    def request(self, method='GET', route='/', headers=None):
        with closing(http.client.HTTPConnection(*self.server.server_address, timeout=3)) as client:
            client.request(method, route, headers=headers or {})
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


if __name__ == '__main__':
    unittest.main()
