import fcntl
import hashlib
import http.client
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from snapshot_cache import SnapshotCache
from serve_review import make_server, patch_jobs
import finding_discussion
import github_credential
import model_catalog
import model_config
import patch_retry
import review_records
import review_submission
import run_now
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

    def test_patch_job_progress_is_available_to_the_admin_dashboard(self):
        root = self.db.parent
        jobs = root / 'jobs'
        directory = jobs / ('a' * 64)
        directory.mkdir(parents=True)
        (directory / 'job.json').write_text(json.dumps({
            'repo': 'owner/project', 'ghsa': 'GHSA-2345-6789-cfgh', 'status': 'revising',
            'step': 'Applying maintainer feedback', 'revision': 2,
            'url': 'https://github.com/owner/project-ghsa-2345-6789-cfgh/pull/1'}))
        broken = jobs / ('b' * 64)
        broken.mkdir()
        (broken / 'job.json').write_text(json.dumps({'repo': 'owner/project', 'ghsa': 'bad', 'status': 'revising'}))
        merged = jobs / ('c' * 64)
        merged.mkdir()
        (merged / 'job.json').write_text(json.dumps({
            'repo': 'owner/project', 'ghsa': 'GHSA-2345-6789-cfgh', 'status': 'pull_request_merged'}))
        result = patch_jobs(jobs)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['status'], 'revising')
        self.assertEqual(result[0]['step'], 'Applying maintainer feedback')
        self.assertEqual(result[0]['revision'], 2)
        self.assertTrue(result[0]['updated_at'].endswith('Z'))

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
        self.assertIn('Dismissed</th><td>1', page)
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
            self.assertIn('Dismissed</th><td>1', page)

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

    def test_scanner_rejections_skip_the_review_queue(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        work = root / 'runs/project'
        (work / 'meta.json').parent.mkdir(parents=True)
        (work / 'meta.json').write_text('{"repo":"owner/project"}')
        for index, state in enumerate(('REJECTED', 'DUPLICATE'), 1):
            directory = work / 'itemdb/findings' / state
            directory.mkdir(parents=True)
            (directory / f'CC-{index:02d}-example.md').write_text(
                f'---\nid: CC-{index:02d}\nstatus: {state}\ntitle: Example\n---\n## Summary\nExample.\n')
        rows = review_records.inventory(root, self.db)['findings']
        self.assertEqual({row['state'] for row in rows}, {'Rejected', 'Duplicate'})
        self.assertEqual({row['review'] for row in rows}, {'not_applicable'})

    def test_finding_detail_links_the_pinned_source_and_explains_a_rejection(self):
        root = self.db.parent
        work = root / 'runs/project'
        directory = work / 'itemdb/findings/REJECTED'
        directory.mkdir(parents=True)
        commit = 'a' * 40
        (work / 'meta.json').write_text(json.dumps({'repo': 'owner/project', 'commit': commit, 'model': 'openrouter/vendor/x'}))
        (directory / 'CC-01-missing-check.md').write_text(
            '---\nid: CC-01\nstatus: REJECTED\ntitle: Missing check\nfiles:\n'
            '  - src/pkg/handler/autologin/autologin.go\n---\n'
            '## Summary\nA short summary.\n\n'
            '## Affected code\nCallers in `src/pkg/handler/autologin/autologin.go:42-47` reach the sink.\n\n'
            '## Counter-analysis\nReviewer conclusion: a framework guard makes this unreachable.\n\n'
            '## Validation result\nNo reproduction was possible.\n')
        row = review_records.inventory(root, self.db)['findings'][0]
        self.assertEqual(row['state'], 'Rejected')
        self.assertEqual(row['sources'][0]['url'],
                         f'https://github.com/owner/project/blob/{commit}/pkg/handler/autologin/autologin.go#L42-L47')
        self.assertEqual(row['sources'][0]['label'], 'pkg/handler/autologin/autologin.go:42-47')
        self.assertIn('Reviewer conclusion', row['rejection_reason'])
        self.assertIn('No reproduction was possible', row['rejection_reason'])
        self.assertEqual(row['run_model'], 'openrouter/vendor/x')
        markdown = review_records.source_links('owner/project', commit, [], {
            'affected_code': 'See `src/docs/SECURITY.md:3` for the policy.'})
        self.assertEqual(markdown[0]['url'],
                         f'https://github.com/owner/project/blob/{commit}/docs/SECURITY.md?plain=1#L3')

    def test_manual_submission_marks_the_description_and_uses_a_latest_revision(self):
        root = self.db.parent
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('example/project\n')
        work = root / 'runs/project'
        finding = work / 'itemdb/findings/CONFIRMED/CC-01-test.md'
        finding.parent.mkdir(parents=True)
        (work / 'meta.json').write_text(json.dumps({'repo': 'example/project'}))
        evidence = work / 'itemdb/evidence/CC-01/check.txt'
        evidence.parent.mkdir(parents=True)
        evidence.write_text('fixture')
        finding.write_text(
            '---\nid: CC-01\nstatus: CONFIRMED\nconfidence: CONFIRMED\ntitle: Test record\n---\n'
            '## Summary\nOriginal summary\n\n## Remediation idea\nOriginal fix\n')
        row = review_records.saved_findings(root)[0]
        finding_discussion._save(root, 'example/project#CC-01', {
            'base': {'summary': 'Original summary', 'remediation': 'Original fix'},
            'messages': [],
            'revisions': [{'number': 1, 'summary': 'Clearer summary', 'remediation': 'Clearer fix',
                           'at': '2026-01-01T00:00:00Z', 'model': 'openrouter/vendor/x'}],
            'applied': None,
        })
        preview = review_submission.handle(root, self.db, 'preview', {
            'repo': 'example/project', 'id': 'CC-01', 'mode': 'report', 'manual': True})
        self.assertTrue(preview['payload']['description'].startswith(
            '> Manually reviewed and submitted by a maintainer.\n\n## Summary\nClearer summary'))
        self.assertIn('Clearer fix', preview['payload']['description'])
        with patch.object(github_credential, 'worker_token', return_value='fixture'), \
                patch.object(review_submission, 'github', return_value={'ghsa_id': 'GHSA-2345-6789-cfgh'}):
            review_submission.handle(root, self.db, 'send', {
                'repo': 'example/project', 'id': 'CC-01', 'mode': 'report', 'manual': True,
                'digest': preview['digest']})
        with closing(sqlite3.connect(self.db)) as db:
            entry = json.loads(db.execute("SELECT data FROM submissions").fetchone()[0])
        self.assertTrue(entry['manual'])
        # Automatic submission keeps the file text and adds no review marker.
        row = review_records.saved_findings(root)[0]
        self.assertEqual(row['summary'], 'Original summary')
        finding_discussion.apply_latest(root, row)
        self.assertIn('## Summary\n\nClearer summary', finding.read_text())

    def test_finding_discussion_overlays_a_revision_and_applies_it_to_the_report(self):
        root = self.db.parent
        work = root / 'runs/project'
        finding = work / 'itemdb/findings/REJECTED/CC-01-example.md'
        finding.parent.mkdir(parents=True)
        (work / 'meta.json').write_text('{"repo":"owner/project"}')
        finding.write_text(
            '---\nid: CC-01\nstatus: REJECTED\ntitle: Example\nupdated_at: "2026-01-01"\n---\n'
            '# Summary\nOld summary\n\n# Remediation idea\nOld fix\n\n# Notes\nKeep this note.\n')
        finding_discussion._save(root, 'owner/project#CC-01', {
            'base': {'summary': 'Old summary', 'remediation': 'Old fix'},
            'messages': [{'role': 'user', 'text': 'Simplify it', 'at': '2026-01-01T00:00:00Z'},
                         {'role': 'assistant', 'text': 'Here is a shorter version.', 'at': '2026-01-01T00:00:01Z'}],
            'revisions': [{'number': 1, 'summary': 'New summary', 'remediation': 'New fix',
                           'at': '2026-01-01T00:00:01Z', 'model': 'openrouter/vendor/x'}],
            'applied': None,
        })
        row = review_records.saved_findings(root)[0]
        review_records.inventory(root, self.db)
        overlay = review_records.saved_findings(root)[0]
        finding_discussion.overlay_rows(root, [overlay])
        self.assertEqual((overlay['summary'], overlay['original_summary']), ('New summary', 'Old summary'))
        self.assertEqual(finding_discussion.view(root, overlay)['messages'][0]['text'], 'Simplify it')
        finding_discussion.apply_latest(root, overlay)
        text = finding.read_text()
        self.assertIn('# Summary\n\nNew summary', text)
        self.assertIn('# Remediation idea\n\nNew fix', text)
        self.assertIn('# Notes\nKeep this note.', text)
        self.assertNotIn('updated_at: "2026-01-01"', text)

    def test_finding_agent_runs_read_only_and_saves_a_revision(self):
        root = self.db.parent
        work = root / 'runs/project'
        (work / 'src').mkdir(parents=True)
        (work / 'src/api.py').write_text('fixture\n')
        (work / 'meta.json').write_text(json.dumps({'repo': 'owner/project', 'model': 'openrouter/vendor/run'}))
        finding = work / 'itemdb/findings/CONFIRMED/CC-01-example.md'
        finding.parent.mkdir(parents=True)
        evidence = work / 'itemdb/evidence/CC-01/check.txt'
        evidence.parent.mkdir(parents=True)
        evidence.write_text('fixture')
        finding.write_text('---\nid: CC-01\nstatus: CONFIRMED\ntitle: Example\n---\n'
                           '## Summary\nOld summary\n\n## Remediation idea\nOld fix\n')
        identity = hashlib.sha256(b'owner/project#CC-01').hexdigest()[:16]
        binary = root / 'fake-opencode'
        binary.write_text('#!/bin/sh\n'
                          'dir=""\n'
                          'while [ $# -gt 0 ]; do\n'
                          '  if [ "$1" = "--dir" ]; then dir="$2"; shift 2; else shift; fi\n'
                          'done\n'
                          f'printf \'{{"reply":"Useful answer","summary":"Clearer summary"}}\' > '
                          f'"$dir/.finding-agent/{identity}/reply.json"\n')
        binary.chmod(0o755)
        self.enterContext(patch.dict(os.environ, OPENCODE_V1_BIN=str(binary)))
        row = review_records.saved_findings(root)[0]
        with patch.object(finding_discussion.providers, 'key', return_value='fixture-key'):
            result = finding_discussion.ask(root, row, 'Simplify the summary', ['openrouter/vendor/run'])
        self.assertEqual(result['messages'][0]['text'], 'Simplify the summary')
        self.assertEqual(result['messages'][1]['text'], 'Useful answer')
        self.assertEqual(result['revision']['summary'], 'Clearer summary')
        self.assertEqual(result['original']['summary'], 'Old summary')
        overlay = review_records.saved_findings(root)[0]
        finding_discussion.overlay_rows(root, [overlay])
        self.assertEqual((overlay['summary'], overlay['original_summary']), ('Clearer summary', 'Old summary'))

    def test_finding_discussion_routes_require_auth_and_use_the_saved_finding(self):
        root = self.db.parent
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('owner/project\n')
        work = root / 'runs/project'
        work.mkdir(parents=True)
        (work / 'meta.json').write_text('{"repo":"owner/project","model":"openrouter/vendor/run"}')
        finding = work / 'itemdb/findings/REJECTED/CC-01-example.md'
        finding.parent.mkdir(parents=True)
        finding.write_text('---\nid: CC-01\nstatus: REJECTED\ntitle: Example\n---\n## Summary\nOld summary\n')
        headers = self.start_admin(root)
        self.assertEqual(self.request(route='/api/finding/discussion?repo=owner/project&id=CC-01')[0], 401)
        status, _, body = self.request(route='/api/finding/discussion?repo=owner/project&id=CC-01', headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['messages'], [])
        with patch.object(finding_discussion, 'ask',
                          return_value={'messages': [{'role': 'assistant', 'text': 'Answer'}],
                                        'revision': None, 'original': None}) as ask:
            status, _, body = self.request('POST', '/api/finding/ask', headers, json.dumps({
                'repo': 'owner/project', 'id': 'CC-01', 'question': 'Why was this rejected?'}))
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)['messages'][0]['text'], 'Answer')
        self.assertEqual(ask.call_args.args[1]['id'], 'CC-01')
        self.assertEqual(ask.call_args.args[1]['run_model'], 'openrouter/vendor/run')

    def test_date_only_timestamps_keep_the_report_time_and_submission_method(self):
        root = self.db.parent
        work = root / 'runs/project'
        directory = work / 'itemdb/findings/CONFIRMED'
        directory.mkdir(parents=True)
        (work / 'meta.json').write_text('{"repo":"owner/project"}')
        today = datetime.now().date().isoformat()
        finding = directory / 'CC-01-example.md'
        finding.write_text(
            f'---\nid: CC-01\nstatus: CONFIRMED\ncreated_at: "{today}"\n'
            f'updated_at: "{today}"\ntitle: Example\n---\n## Summary\nExample.\n')
        row = review_records.inventory(root, self.db)['findings'][0]
        # The report only records a date; the dashboard also shows a time.
        self.assertRegex(row['created_at'], r'T\d{2}:\d{2}:\d{2}')
        self.assertEqual(row['created_at'][:10], today)
        self.assertEqual(row['updated_at'][:10], today)

        with closing(sqlite3.connect(self.db)) as db:
            db.execute('CREATE TABLE submissions (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('CREATE TABLE github_status (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('CREATE TABLE private_patches (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('INSERT INTO submissions VALUES (?, ?)', (
                'owner/project#CC-01',
                json.dumps({'status': 'submitted', 'method': 'advisory',
                            'at': '2026-04-05T06:07:08Z',
                            'ghsa_id': 'GHSA-2345-6789-cfgh'})))
            db.execute('INSERT INTO github_status VALUES (?, ?)', (
                'owner/project#CC-01',
                json.dumps({'ghsa_id': 'GHSA-2345-6789-cfgh', 'state': 'draft',
                            'private_fork': 'owner/project-ghsa-2345-6789-cfgh'})))
            db.execute('INSERT INTO private_patches VALUES (?, ?)', (
                'owner/project#GHSA-2345-6789-cfgh',
                json.dumps({'status': 'pull_request_opened', 'step': 'Draft pull request opened',
                            'fork': 'owner/project-ghsa-2345-6789-cfgh'})))
            db.commit()
        row = review_records.inventory(root, self.db)['findings'][0]
        self.assertEqual(row['method'], 'advisory')
        self.assertEqual(row['submitted_at'], '2026-04-05T06:07:08Z')
        self.assertEqual(row['patch'], 'pull_request_opened')
        self.assertEqual(row['patch_step'], 'Draft pull request opened')

    def test_private_desk_indexes_findings_and_persists_only_authorized_changes(self):
        root = self.db.parent
        self.enterContext(patch.dict('os.environ', XDG_CONFIG_HOME=str(root), GITHUB_TOKEN='fixture-environment',
                                     T4P_DATA_ROOT=str(root), T4P_STATE_DIR=''))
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
        status, _, usage = self.request(route='/usage.json')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(usage)['models'], [])
        def inventory():
            return json.loads(self.request(route='/api/inventory', headers=headers)[2])
        self.assertGreater(inventory()['disk']['total'], 0)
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
        with self.assertLogs('serve_review', level='INFO') as log:
            self.assertEqual(self.request('POST', '/api/github-token', body=body)[0], 401)
            status, response_headers, _ = self.request('POST', '/api/github-token', headers, body)
            self.assertEqual(status, 200)
            self.assertEqual(self.request('GET', '/api/inventory?fixture-query-secret')[0], 401)
        self.assertIn(f"id={response_headers['X-Request-ID']} method=POST route=/api/github-token status=200", log.output[1])
        self.assertIn('method=GET route=/api/inventory status=401', log.output[2])
        for private in (secret, headers['X-Admin-Token'], 'fixture-query-secret'):
            self.assertNotIn(private, '\n'.join(log.output))
        self.assertEqual(github_credential.worker_token(), secret)
        self.assertEqual(github_credential.path().stat().st_mode & 0o777, 0o600)
        self.assertTrue(inventory()['github_token_saved'])
        self.assertEqual(inventory()['github_token_preview'], '••••oken')
        self.assertNotIn(secret, json.dumps(inventory()))
        self.assertEqual(self.request('POST', '/api/github-token', headers, '{"token":null}')[0], 200)
        self.assertEqual(github_credential.worker_token(), 'fixture-environment')

        def post(path, **body):
            return self.request('POST', path, headers, json.dumps(body))[0]
        self.assertEqual(inventory()['stages']['service'], 'unavailable')
        self.assertIn('docker', inventory()['stages'])
        self.assertEqual(inventory()['stages']['run'], {'enabled': False, 'interval_minutes': 360, 'jobs': 1})
        self.assertEqual(post('/api/report-stages', repo=None, field='phase_enabled', value={'phase': '5', 'enabled': True}), 200)
        self.assertEqual(inventory()['stages']['phases'], ['1', '2', '3', '4', '5'])
        self.assertEqual(post('/api/report-stages', repo=None, field='phase_enabled', value={'phase': '5', 'enabled': 'maybe'}), 409)
        self.assertEqual(post('/api/report-stages', repo=None, field='enabled', value=True), 200)
        self.assertEqual(post('/api/report-stages', repo=None, field='interval_minutes', value=1440), 200)
        self.assertEqual(post('/api/report-stages', repo=None, field='jobs', value=3), 200)
        self.assertEqual(inventory()['stages']['run'], {'enabled': True, 'interval_minutes': 1440, 'jobs': 3})
        self.assertEqual(post('/api/report-stages', repo=None, field='jobs', value=9), 409)
        self.assertEqual(post('/api/report-stages', repo='owner/project', field='phase_model', value={'phase': '2', 'model': 'vendor/x'}), 200)
        self.assertEqual(inventory()['stages']['targets']['owner/project']['models'], {'2': ['openrouter/vendor/x']})
        config = root / 'config/repos.txt'
        self.assertEqual(post('/api/targets', repo='https://github.com/acme/new.git', action='add'), 200)
        self.assertEqual(post('/api/targets', repo='Acme/New', action='add'), 200)
        self.assertEqual(config.read_text().count('acme/new'), 1)
        edge = {'from': 'owner/project', 'to': 'acme/new', 'kind': 'runtime-backend',
                'direction': 'outbound', 'validation': 'static'}
        self.assertEqual(post('/api/relations', action='save', edge=edge), 200)
        self.assertEqual(inventory()['relations']['owner/project']['edges'][0]['to'], 'acme/new')
        clone = root / 'targets/owner-project'
        clone.mkdir(parents=True)
        (clone / 'README.md').write_text('Calls ghcr.io/acme/new:latest\n')
        self.assertEqual(post('/api/relations', action='infer', repo='owner/project'), 200)
        inferred = inventory()['relations']['owner/project']['edges']
        self.assertEqual(inferred[0]['source'], 'declared')
        self.assertTrue(any(item['source'] == 'declared' for item in inferred))
        self.assertEqual(post('/api/relations', action='delete', **{
            'from': 'owner/project', 'to': 'acme/new', 'source': 'declared'}), 200)
        fallback = inventory()['relations']['owner/project']['edges']
        self.assertEqual([(item['to'], item['source']) for item in fallback],
                         [('acme/new', 'inferred')])
        self.assertEqual(post('/api/relations', action='delete', **{
            'from': 'owner/project', 'to': 'acme/new', 'source': 'inferred'}), 200)
        self.assertFalse(any(item['to'] == 'acme/new'
                             for item in inventory()['relations']['owner/project']['edges']))
        self.assertNotIn('acme/new', public_status(root/'runs', self.db, config)['pool'])
        self.assertTrue(inventory()['stages']['targets']['acme/new']['excluded'])
        self.assertFalse(next(p['autosubmit'] for p in inventory()['projects'] if p['repo'] == 'acme/new'))
        self.assertEqual(post('/api/report-stages', repo='acme/new', field='submit_advisories', value=True), 200)
        self.assertTrue(next(p['autosubmit'] for p in inventory()['projects'] if p['repo'] == 'acme/new'))
        self.assertEqual(post('/api/targets', repo='acme/new', action='remove'), 200)
        self.assertEqual(post('/api/targets', repo='acme/new', action='add'), 200)
        # Restoring a removed target keeps its autosubmit choice.
        self.assertTrue(next(p['autosubmit'] for p in inventory()['projects'] if p['repo'] == 'acme/new'))
        self.assertEqual(post('/api/patch-model', repo=None, model='vendor/default'), 200)
        self.assertEqual(post('/api/patch-model', repo='acme/new', model='vendor/custom'), 200)
        self.assertEqual(model_config.patch_model('Acme/New', None), 'openrouter/vendor/custom')
        self.assertEqual(model_config.patch_model('acme/new', 'vendor/cli'), 'openrouter/vendor/cli')
        # A model on another provider keeps its provider, and only a valid model is saved.
        self.assertEqual(post('/api/patch-model', repo='acme/new', model='zai-coding-plan/glm-5.4'), 200)
        self.assertEqual(model_config.patch_model('acme/new', None), 'zai-coding-plan/glm-5.4')
        self.assertEqual(post('/api/patch-model', repo='acme/new', model='bad model'), 400)
        self.assertEqual(model_config.patch_model('acme/new', None), 'zai-coding-plan/glm-5.4')
        self.assertEqual(post('/api/patch-model', repo='acme/new', model=''), 200)
        self.assertEqual(model_config.patch_model('acme/new', None), 'openrouter/vendor/default')
        self.assertEqual(post('/api/targets', repo='acme/new', action='remove'), 200)
        self.assertNotIn('acme/new', config.read_text())
        self.assertEqual(next(p['visibility'] for p in inventory()['projects'] if p['repo']=='acme/new'), 'Unlisted')

    def test_batch_review_updates_selected_findings_and_skips_submitted_ones(self):
        root = self.db.parent
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('owner/project\n')
        work = root / 'runs/project'
        for fid in ('CC-01', 'CC-02', 'CC-03'):
            directory = work / 'itemdb/findings/PENDING'
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f'{fid}-example.md').write_text(
                f'---\ntitle: Example {fid}\n---\n## Summary\nReview {fid}.\n')
        (work / 'meta.json').write_text('{"repo":"owner/project"}')
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('CREATE TABLE submissions (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('INSERT INTO submissions VALUES (?, ?)',
                       ('owner/project#CC-02', json.dumps({'status': 'submitted'})))
            db.commit()
        headers = self.start_admin(root)

        def inventory():
            return {row['id']: row for row in json.loads(
                self.request(route='/api/inventory', headers=headers)[2])['findings']}

        body = json.dumps({
            'items': [{'repo': 'owner/project', 'id': 'CC-01'}, {'repo': 'owner/project', 'id': 'CC-02'},
                      {'repo': 'owner/project', 'id': 'CC-03'}, {'repo': 'owner/project', 'id': 'CC-99'}],
            'decision': 'irrelevant',
        })
        self.assertEqual(self.request('POST', '/api/review/batch', body=body)[0], 401)
        status, _, payload = self.request('POST', '/api/review/batch', headers, body)
        self.assertEqual(status, 200)
        result = json.loads(payload)
        self.assertEqual([item['id'] for item in result['updated']], ['CC-01', 'CC-03'])
        self.assertEqual({(item['id'], item['reason']) for item in result['skipped']},
                         {('CC-02', 'submitted'), ('CC-99', 'unavailable')})
        rows = inventory()
        self.assertEqual(rows['CC-01']['review'], 'irrelevant')
        self.assertEqual(rows['CC-02']['review'], 'submitted')
        self.assertEqual(rows['CC-03']['review'], 'irrelevant')

        restore = json.dumps({
            'items': [{'repo': 'owner/project', 'id': 'CC-01'}, {'repo': 'owner/project', 'id': 'CC-03'}],
            'decision': 'open',
        })
        status, _, payload = self.request('POST', '/api/review/batch', headers, restore)
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(payload)['updated']), 2)
        rows = inventory()
        self.assertEqual(rows['CC-01']['review'], 'open')
        self.assertEqual(rows['CC-03']['review'], 'open')
        self.assertEqual(self.request('POST', '/api/review/batch', headers,
                                      json.dumps({'items': [], 'decision': 'irrelevant'}))[0], 409)
        self.assertEqual(self.request('POST', '/api/review/batch', headers,
                                      json.dumps({'items': [{'repo': 'owner/project', 'id': 'CC-01'}],
                                                  'decision': 'maybe'}))[0], 409)

    def test_admin_run_details_show_the_stage_but_public_status_does_not(self):
        root = self.db.parent
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('owner/project\n')
        work = root / 'runs/owner-project'
        work.mkdir(parents=True)
        (work / 'meta.json').write_text(json.dumps({
            'repo': 'owner/project', 'started_at': '2026-02-01T10:00:00+00:00',
        }))
        events = [
            # An older run must not leak into the current run's history.
            {'ts': '2026-01-31T09:00:00Z', 'phase': '6', 'state': 'done', 'exit': 0},
            {'ts': '2026-02-01T10:00:01Z', 'phase': '1', 'state': 'running', 'exit': 0},
            {'ts': '2026-02-01T10:01:00Z', 'phase': '1', 'state': 'done', 'exit': 0},
            {'ts': '2026-02-01T10:01:01Z', 'phase': '2', 'state': 'running', 'exit': 0},
        ]
        (work / 'events.jsonl').write_text(''.join(json.dumps(event) + '\n' for event in events))
        # This test changes a lock outside the HTTP write routes, so read live.
        headers = self.start_admin(root, inventory_ttl=0)

        with (work / '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            inventory = json.loads(self.request(route='/api/inventory', headers=headers)[2])
            public = public_status(root / 'runs', self.db, root / 'config/repos.txt')
        project = next(item for item in inventory['projects'] if item['repo'] == 'owner/project')
        self.assertTrue(project['running'])
        self.assertEqual(project['run']['phase'], '2')
        self.assertEqual(project['run']['state'], 'running')
        self.assertEqual([(event['phase'], event['state']) for event in project['run']['history']],
                         [('1', 'running'), ('1', 'done'), ('2', 'running')])

        self.assertEqual(public['running'], ['owner/project'])
        self.assertNotIn('phase', json.dumps(public))
        self.assertNotIn('Recon', json.dumps(public))

        # The lock is gone, so an unfinished last event is reported as interrupted.
        inventory = json.loads(self.request(route='/api/inventory', headers=headers)[2])
        project = next(item for item in inventory['projects'] if item['repo'] == 'owner/project')
        self.assertFalse(project['running'])
        self.assertEqual(project['run']['state'], 'interrupted')

    def test_zai_usage_cache_is_read_without_the_api_key(self):
        root = self.db.parent
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('owner/project\n')
        cache = root / 'state/zai-usage.json'
        cache.parent.mkdir()
        cache.write_text(json.dumps({
            'version': 1, 'source': 'live', 'updated_at': 1796599591,
            'attempted_at': 1796599591, 'configured': True,
            'plan': {'level': 'lite'},
            'limits': {'five_hour': {
                'name': 'five_hour', 'label': '5-hour quota', 'used': 165,
                'total': 2000, 'remaining': 1834, 'percentage': 8.2,
                'reset': 1796609113074}},
        }))
        headers = self.start_admin(root)
        data = json.loads(self.request(route='/api/inventory', headers=headers)[2])
        five = data['zai_usage']['limits']['five_hour']
        self.assertEqual((five['used'], five['total'], five['percentage']), (165, 2000, 8.2))
        self.assertEqual(data['zai_usage']['plan']['level'], 'lite')
        self.assertEqual(data['zai_usage']['updated_at'], 1796599591)
        # Entrypoint names are public status, but a key value never is.
        self.assertNotIn('secret', json.dumps(data))

    def test_usage_payload_is_shared_between_reads(self):
        root = self.db.parent
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('owner/project\n')
        self.start_admin(root, inventory_ttl=30)
        with patch('serve_review.usage_status', return_value={'models': [], 'points': []}) as build:
            first = self.request(route='/usage.json')
            second = self.request(route='/usage.json')
        self.assertEqual((first[0], first[2]), (second[0], second[2]))
        self.assertEqual(build.call_count, 1)

    def start_admin(self, root, token='test-key', **options):
        """Serve the private dashboard for ``root``; later requests go to it."""
        admin = make_server(self.db, port=0, data_root=root, token=token, **options)
        thread = threading.Thread(target=admin.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(admin.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(admin.shutdown)
        self.server = admin
        return {'X-Admin-Token': token, 'Content-Type': 'application/json'}

    def test_a_temporary_patch_error_can_be_retried_from_the_dashboard(self):
        root = self.db.parent
        jobs = root / 'jobs'
        job_path = patch_retry.job_directory(jobs, 'owner/project', 'GHSA-2345-6789-cfgh') / 'job.json'
        job_path.parent.mkdir(parents=True)
        job_path.write_text(json.dumps({
            'repo': 'owner/project', 'ghsa': 'GHSA-2345-6789-cfgh',
            'status': 'retryable_error', 'step': 'Could not complete the recorded job step.'}))
        headers = self.start_admin(root, jobs=jobs)
        body = json.dumps({'repo': 'owner/project', 'ghsa': 'GHSA-2345-6789-cfgh'})
        self.assertEqual(self.request('POST', '/api/patch-retry', headers, body)[0], 200)
        self.assertEqual(json.loads(job_path.read_text())['status'], 'retry_requested')
        # A repeated click while the worker has not started yet is harmless.
        self.assertEqual(self.request('POST', '/api/patch-retry', headers, body)[0], 200)
        job_path.write_text(json.dumps({
            'repo': 'owner/project', 'ghsa': 'GHSA-2345-6789-cfgh',
            'status': 'pull_request_opened'}))
        status, _, message = self.request('POST', '/api/patch-retry', headers, body)
        self.assertEqual(status, 409)
        self.assertIn('not waiting for a manual retry', message)

    def test_default_scan_model_and_model_lists_are_saved_and_read_without_network(self):
        root = self.db.parent
        self.enterContext(patch.dict('os.environ', {
            'XDG_CONFIG_HOME': str(root), 'T4P_DATA_ROOT': str(root), 'T4P_STATE_DIR': '',
            'OPENROUTER_API_KEY': '', 'ZAI_API_KEY': '', 'ZHIPU_API_KEY': '', 'OPENCODE_API_KEY': '',
        }))
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('owner/project\n')
        headers = self.start_admin(root)

        def post(path, **body):
            return self.request('POST', path, headers, json.dumps(body))[0]

        def inventory():
            return json.loads(self.request(route='/api/inventory', headers=headers)[2])

        def stages():
            return inventory()['stages']

        # The default model chain is shared by the scanner and the patch worker.
        self.assertEqual(post('/api/scan-model', model='openrouter/vendor/scan'), 200)
        self.assertEqual((root / 'config/model.txt').read_text(), 'openrouter/vendor/scan\n')
        self.assertEqual((stages()['base'], stages()['base_saved']), ('openrouter/vendor/scan',) * 2)
        self.assertEqual(post('/api/scan-model', model='zai-coding-plan/glm-5.4'), 200)
        self.assertEqual(stages()['base'], 'zai-coding-plan/glm-5.4')
        # The same chain is the patch worker's inherited default.
        self.assertEqual(inventory()['default_model'], 'zai-coding-plan/glm-5.4')
        for body in ({'model': 'bad model'}, {'model': 'just-a-model'}, {'model': 4}, {'model': None}, {}):
            with self.subTest(body=body):
                self.assertEqual(post('/api/scan-model', **body), 400)
                self.assertEqual(stages()['base'], 'zai-coding-plan/glm-5.4')
        self.assertEqual(post('/api/scan-model', model=''), 200)
        self.assertFalse((root / 'config/model.txt').exists())
        self.assertEqual((stages()['base'], stages()['base_saved']), (stages()['base_default'], ''))
        # Entrypoint keys saved in the dashboard live in the same SQLite database.
        secret = 'oc_sk_test_0123456789'
        self.assertEqual(post('/api/provider-keys', provider='opencode-go', key=secret), 200)
        saved = {item['id']: item for item in inventory()['providers']}
        self.assertEqual((saved['opencode-go']['source'], saved['opencode-go']['configured']), ('database', True))
        self.assertNotIn(secret, json.dumps(inventory()))
        self.assertEqual(post('/api/provider-keys', provider='nope', key=secret), 400)
        self.assertEqual(post('/api/provider-keys', provider='opencode-go', key='bad key with spaces'), 400)
        self.assertEqual(post('/api/provider-keys', provider='opencode-go', key=None), 200)
        self.assertEqual({item['id']: item['source'] for item in inventory()['providers']}['opencode-go'], 'missing')
        self.assertEqual(post('/api/provider-billing', provider='opencode-go', plan='plus'), 200)
        billing = inventory()['provider_billing']
        self.assertEqual((billing['opencode-go']['plan'], billing['opencode-go']['monthly_price_usd']),
                         ('plus', 40.0))
        self.assertEqual(post('/api/provider-billing', provider='opencode-go', plan=None), 200)
        billing = inventory()['provider_billing']
        self.assertEqual((billing['opencode-go']['plan'], billing['opencode-go']['monthly_price_usd']),
                         ('go', 10.0))
        self.assertEqual(billing['zai-coding-plan']['plan'], 'lite')
        # This service holds no provider key, so it only reads the list the scanner saved.
        self.assertEqual(self.request(route='/api/models')[0], 401)
        self.assertEqual(json.loads(self.request(route='/api/models', headers=headers)[2]), {'providers': {}})
        lists = {'openrouter': [{'id': 'vendor/x', 'name': 'Vendor X'}], 'zai-coding-plan': [{'id': 'glm-5.4'}]}
        cache = model_catalog.default_path(root)
        model_catalog.Catalog(cache, {provider: (lambda saved=saved: saved) for provider, saved in lists.items()},
                              {'zai-coding-plan': lambda: True}).refresh_due()
        served = json.loads(self.request(route='/api/models', headers=headers)[2])['providers']
        self.assertEqual(sorted(served), ['openrouter', 'zai-coding-plan'])
        self.assertEqual({key: value for key, value in served['openrouter'].items() if key != 'fetched_at'},
                         {'label': 'OpenRouter', 'models': [{'id': 'vendor/x', 'name': 'Vendor X'}], 'refreshing': False,
                          'error': None, 'waiting_for_key': False, 'key_configured': None})
        self.assertTrue(served['openrouter']['fetched_at'])
        self.assertEqual((served['zai-coding-plan']['key_configured'], served['zai-coding-plan']['models']),
                         (True, [{'id': 'glm-5.4'}]))
        cache.write_text('broken')
        self.assertEqual(json.loads(self.request(route='/api/models', headers=headers)[2]), {'providers': {}})
        # A caller may hand over the lists another way.
        injected = {'providers': {'openrouter': {'label': 'OpenRouter', 'models': [{'id': 'injected', 'name': 'injected'}]}}}

        class Lists:
            def snapshot(self):
                return injected

        headers = self.start_admin(root, catalog=Lists())
        self.assertEqual(json.loads(self.request(route='/api/models', headers=headers)[2]), injected)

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

    def test_private_reporting_rejection_records_the_repository_route(self):
        root = self.db.parent
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('example/project\n')
        work = root / 'runs/project'
        finding = work / 'itemdb/findings/CONFIRMED/CC-01-test.md'
        finding.parent.mkdir(parents=True)
        (work / 'meta.json').write_text('{"repo":"example/project"}')
        evidence = work / 'itemdb/evidence/CC-01/check.txt'
        evidence.parent.mkdir(parents=True)
        evidence.write_text('fixture')
        finding.write_text('---\nid: CC-01\nstatus: CONFIRMED\nconfidence: CONFIRMED\ntitle: Test record\n---\n'
                           '## Summary\nTest summary\n')
        args = dict(repo='example/project', id='CC-01', mode='report')
        def handle(action, **extra):
            return review_submission.handle(root, self.db, action, {**args, **extra})
        preview = handle('preview')
        rejected = HTTPError(
            'https://api.github.com', 403, 'Forbidden', {},
            io.BytesIO(b'{"message":"Repository does not have private vulnerability reporting enabled"}'))
        with (patch.object(github_credential, 'worker_token', return_value='fixture'),
              patch.object(review_submission, 'github', side_effect=rejected),
              patch.object(review_submission.security_route, 'inspect',
                           return_value={'status': 'public_notice', 'has_issues': True}),
              patch.object(review_submission.security_route, 'notify',
                           return_value={'number': 4, 'url': 'https://github.com/example/project/issues/4'}) as notify):
            result = handle('send', digest=preview['digest'])
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['reason'], 'private_vulnerability_reporting_disabled')
        self.assertEqual(result['issue_url'], 'https://github.com/example/project/issues/4')
        notify.assert_called_once()
        with closing(sqlite3.connect(self.db)) as db:
            entry = json.loads(db.execute("SELECT data FROM submissions WHERE finding_key='example/project#CC-01'").fetchone()[0])
        self.assertEqual(entry['status'], 'blocked')
        self.assertEqual(entry['blocked_reason'], 'private_vulnerability_reporting_disabled')
        self.assertTrue(review_submission.pending_retry(entry, datetime.now(timezone.utc)))
        self.assertEqual(handle('preview')['payload']['summary'], 'Test record')

    def test_automatic_submission_previews_then_sends_on_the_reviewed_path(self):
        root = self.db.parent
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('example/project\nother/project\nthird/project\n')
        for repo, work, fid in (('example/project', 'project', 'CC-01'), ('other/project', 'other', 'CC-02'),
                                ('third/project', 'third', 'CC-03'), ('unlisted/project', 'unlisted', 'CC-04')):
            finding = root / 'runs' / work / 'itemdb/findings/CONFIRMED' / f'{fid}-test.md'
            finding.parent.mkdir(parents=True)
            (root / 'runs' / work / 'meta.json').write_text(json.dumps({'repo': repo}))
            evidence = root / 'runs' / work / 'itemdb/evidence' / fid / 'check.txt'
            evidence.parent.mkdir(parents=True)
            evidence.write_text('fixture')
            finding.write_text(f'---\nid: {fid}\nstatus: CONFIRMED\nseverity: MEDIUM\nconfidence: CONFIRMED\ntitle: Test record\n---\n## Summary\nTest summary\n')
        automatic = review_submission.automatic
        empty = {'previewed': [], 'submitted': [], 'failed': [], 'uncertain': []}
        self.assertEqual(automatic(root, self.db, 'report', 1, dry_run=True), {**empty, 'previewed': ['example/project#CC-01']})
        preview = json.loads((root / 'state/advisories/example-project--CC-01.json').read_text())
        digest = review_submission.handle(root, self.db, 'preview', dict(repo='example/project', id='CC-01', mode='report'))['digest']
        self.assertEqual((preview['digest'], preview['mode']), (digest, 'report'))
        self.assertEqual(preview['payload']['description'], '## Summary\nTest summary')
        self.assertEqual(automatic(root, self.db, 'report', 5, dry_run=True)['previewed'],
                         ['example/project#CC-01', 'other/project#CC-02', 'third/project#CC-03'])
        overrides = root / 'config/scan-overrides.json'
        overrides.write_text(json.dumps({'targets': {'other/project': {'exclude_from_auto_submit': True}}}))
        self.assertEqual(automatic(root, self.db, 'report', 5, dry_run=True)['previewed'],
                         ['example/project#CC-01', 'third/project#CC-03'])
        overrides.write_text('broken')
        with self.assertRaises(review_submission.ReviewError):
            automatic(root, self.db, 'report', 5, dry_run=True)
        overrides.unlink()
        for mode, limit in (('report', 0), ('report', 11), ('report', True), ('bogus', 1)):
            with self.subTest(mode=mode, limit=limit), self.assertRaises(review_submission.ReviewError):
                automatic(root, self.db, mode, limit)
        (root / 'config/schedule.json').write_text(json.dumps({'submit_advisories': True}))
        with patch.object(github_credential, 'worker_token', return_value='fixture'), \
                patch.object(review_submission, 'github', return_value={'ghsa_id': 'GHSA-2345-6789-cfgh'}) as send:
            self.assertEqual(automatic(root, self.db, 'report', 5)['submitted'], ['example/project#CC-01', 'other/project#CC-02', 'third/project#CC-03'])
            self.assertEqual(send.call_count, 3)
            self.assertEqual(automatic(root, self.db, 'report', 5), empty)
            self.assertEqual(send.call_count, 3)
        # Without a token the step stops before anything is reserved.
        (root / 'config/repos.txt').write_text('example/project\nother/project\nthird/project\nunlisted/project\n')
        with patch.object(github_credential, 'worker_token', return_value=''), patch.object(review_submission, 'github') as send:
            with self.assertRaisesRegex(review_submission.ReviewError, 'GitHub token'):
                automatic(root, self.db, 'advisory', 5)
            send.assert_not_called()
        # A rejected send waits before it is retried, and an irrelevant finding is never sent.
        rejected = HTTPError('https://api.github.com', 422, 'Rejected', {}, None)
        with patch.object(github_credential, 'worker_token', return_value='fixture'), \
                patch.object(review_submission, 'github', side_effect=rejected) as send:
            self.assertEqual(automatic(root, self.db, 'advisory', 5)['failed'], ['unlisted/project#CC-04'])
            self.assertEqual(automatic(root, self.db, 'advisory', 5), empty)
            self.assertEqual(send.call_count, 1)
        with closing(sqlite3.connect(self.db)) as db, db:
            entry = json.loads(db.execute("SELECT data FROM submissions WHERE finding_key='unlisted/project#CC-04'").fetchone()[0])
            entry['at'] = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
            db.execute("UPDATE submissions SET data=? WHERE finding_key='unlisted/project#CC-04'", (json.dumps(entry),))
        with patch.object(github_credential, 'worker_token', return_value='fixture'), \
                patch.object(review_submission, 'github', side_effect=rejected) as send:
            self.assertEqual(automatic(root, self.db, 'advisory', 5)['failed'], ['unlisted/project#CC-04'])
            self.assertEqual(send.call_count, 1)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS reviews (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('INSERT INTO reviews VALUES (?, ?)', ('unlisted/project#CC-04', '{"status":"irrelevant"}'))
        self.assertEqual(automatic(root, self.db, 'advisory', 5), empty)

    def test_automatic_submission_respects_the_global_switch_and_rating_thresholds(self):
        root = self.db.parent
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('example/project\n')
        work = root / 'runs/project'
        (work / 'meta.json').parent.mkdir(parents=True)
        (work / 'meta.json').write_text('{"repo":"example/project"}')
        findings = {
            'CC-01': 'severity: LOW\nconfidence: CONFIRMED\n',
            'CC-02': 'severity: HIGH\nconfidence: LOW\nvalidation:\n  status: CONFIRMED\n',
        }
        for fid, ratings in findings.items():
            finding = work / 'itemdb/findings/CONFIRMED' / f'{fid}-test.md'
            finding.parent.mkdir(parents=True, exist_ok=True)
            evidence = work / 'itemdb/evidence' / fid / 'check.txt'
            evidence.parent.mkdir(parents=True, exist_ok=True)
            evidence.write_text('fixture')
            finding.write_text(f'---\nid: {fid}\nstatus: CONFIRMED\n{ratings}title: Test record\n---\n'
                               '## Summary\nTest summary\n')
        schedule = root / 'config/schedule.json'
        empty = {'previewed': [], 'submitted': [], 'failed': [], 'uncertain': []}
        # Live submission stays off even if the caller invokes the step directly.
        with self.assertRaisesRegex(review_submission.ReviewError, 'disabled'):
            review_submission.automatic(root, self.db, 'report', 5)
        self.assertEqual(review_submission.automatic(root, self.db, 'report', 5, dry_run=True), empty)
        schedule.write_text(json.dumps({'submit_advisories': True}))
        self.assertEqual(review_submission.automatic(root, self.db, 'report', 5, dry_run=True), empty)
        schedule.write_text(json.dumps({'submit_advisories': True, 'advisory_min_severity': 'low'}))
        self.assertEqual(review_submission.automatic(root, self.db, 'report', 5, dry_run=True)['previewed'],
                         ['example/project#CC-01'])
        schedule.write_text(json.dumps({'submit_advisories': True, 'advisory_min_severity': 'low',
                                        'advisory_min_confidence': 'low'}))
        self.assertEqual(review_submission.automatic(root, self.db, 'report', 5, dry_run=True)['previewed'],
                         ['example/project#CC-01', 'example/project#CC-02'])

    def test_removed_target_is_purged_but_a_pool_or_running_target_is_kept(self):
        root = self.db.parent
        self.enterContext(patch.dict('os.environ', XDG_CONFIG_HOME=str(root)))
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('owner/project\nother/project\n')
        work = root / 'runs/owner-project'
        finding = work / 'itemdb/findings/PENDING/CC-01-example.md'
        finding.parent.mkdir(parents=True)
        (work / 'meta.json').write_text('{"repo":"owner/project"}')
        finding.write_text('---\ntitle: Example\n---\n## Summary\nExample.\n')
        tools = root / 'state/codeql-tools'
        tools.mkdir(parents=True)
        (tools / 'codeql').write_text('fixture')
        (work / '.tools').symlink_to(tools)
        clone = root / 'targets/owner-project'
        clone.mkdir(parents=True)
        (clone / 'README.md').write_text('fixture')
        (root / 'config/target-visibility.json').write_text(json.dumps({'owner/project': True, 'other/project': False}))
        (root / 'config/scan-overrides.json').write_text(json.dumps({
            'global_phase_models': {'1': 'openrouter/vendor/global'},
            'targets': {'owner/project': {'phases': '1 2'}}}))
        with closing(sqlite3.connect(self.db)) as db, db:
            for table in ('reviews', 'submissions'):
                db.execute(f'CREATE TABLE {table} (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('CREATE TABLE scan_order (repo TEXT PRIMARY KEY COLLATE NOCASE, last_finished_at REAL NOT NULL, last_status INTEGER, runs INTEGER NOT NULL DEFAULT 0)')
            db.execute('INSERT INTO reviews VALUES (?, ?)', ('owner/project#CC-01', '{"status":"irrelevant"}'))
            db.execute('INSERT INTO reviews VALUES (?, ?)', ('other/project#CC-01', '{"status":"irrelevant"}'))
            db.execute('INSERT INTO submissions VALUES (?, ?)', ('owner/project#CC-02', '{"status":"submitted"}'))
            db.execute('INSERT INTO scan_order VALUES (?, ?, ?, ?)', ('owner/project', 1, 0, 1))
            db.execute('INSERT INTO scan_order VALUES (?, ?, ?, ?)', ('other/project', 2, 0, 1))
        previews = root / 'state/advisories'
        previews.mkdir(parents=True)
        (previews / 'owner-project--CC-01.json').write_text('{}')
        (previews / 'other-project--CC-01.json').write_text('{}')
        finding_discussion._save(root, 'owner/project#CC-01', {
            'base': {'summary': 'A', 'remediation': 'B'}, 'messages': [], 'revisions': [], 'applied': None})
        finding_discussion._save(root, 'other/project#CC-01', {
            'base': {'summary': 'A', 'remediation': 'B'}, 'messages': [], 'revisions': [], 'applied': None})
        job = root / 'private-job'
        job.mkdir()
        (job / 'job.json').write_text('{"repo": "owner/project"}')
        saved = model_config.patch_model_path('owner/project')
        model_config.save(saved, 'openrouter/vendor/custom')
        headers = self.start_admin(root, jobs=root)

        def post(action, repo='owner/project'):
            return self.request('POST', '/api/targets', headers, json.dumps({'repo': repo, 'action': action}))

        status, _, page = post('delete')
        self.assertEqual(status, 409)
        self.assertIn('Remove the target from the pool', page)
        self.assertTrue(work.is_dir() and clone.is_dir() and job.is_dir() and saved.is_file())
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM reviews WHERE finding_key LIKE 'owner/project#%'").fetchone()[0], 1)
        self.assertIn('owner/project', json.loads((root / 'config/target-visibility.json').read_text()))

        self.assertEqual(post('remove')[0], 200)
        status, _, page = post('delete')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(page), {'removed': {'records': 2, 'previews': 1, 'patch_jobs': 1,
                                                        'workspace': True, 'clone': True}})
        self.assertFalse(work.exists() or clone.exists() or job.exists() or saved.exists())
        self.assertEqual(sorted(p.name for p in previews.iterdir()), ['other-project--CC-01.json'])
        overrides = json.loads((root / 'config/scan-overrides.json').read_text())
        self.assertEqual(overrides['global_phase_models'], {'1': 'openrouter/vendor/global'})
        self.assertNotIn('owner/project', overrides['targets'])
        self.assertEqual(json.loads((root / 'config/target-visibility.json').read_text()), {'other/project': False})
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM reviews WHERE finding_key LIKE 'owner/project#%'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM submissions WHERE finding_key LIKE 'owner/project#%'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT finding_key FROM reviews").fetchall(), [('other/project#CC-01',)])
            self.assertEqual(db.execute("SELECT repo FROM scan_order").fetchall(), [('other/project',)])
        with closing(sqlite3.connect(finding_discussion.database(root))) as db:
            self.assertEqual(db.execute("SELECT finding_key FROM discussions").fetchall(), [('other/project#CC-01',)])
        self.assertEqual((tools / 'codeql').read_text(), 'fixture')
        projects = json.loads(self.request(route='/api/inventory', headers=headers)[2])['projects']
        self.assertNotIn('owner/project', [project['repo'] for project in projects])

        other = root / 'runs/other-project'
        other.mkdir(parents=True)
        (other / 'meta.json').write_text('{"repo":"other/project"}')
        self.assertEqual(post('remove', 'other/project')[0], 200)
        with (other / '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            status, _, page = post('delete', 'other/project')
            self.assertEqual(status, 409)
            self.assertIn('still running', page)

    def test_resume_queues_an_interrupted_run_from_its_stopped_phase(self):
        root = self.db.parent
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('owner/project\nother/project\n')
        (root / 'config/scan-overrides.json').write_text(json.dumps({
            'targets': {'owner/project': {'phases': '2 3 5'}},
        }))
        (root / 'state').mkdir()
        work = root / 'runs/owner-project'
        work.mkdir(parents=True)
        (work / 'meta.json').write_text(json.dumps({
            'repo': 'owner/project', 'started_at': '2026-02-01T10:00:00+00:00',
        }))
        (work / 'events.jsonl').write_text(''.join(json.dumps(event) + '\n' for event in [
            {'ts': '2026-02-01T10:01:00Z', 'phase': '2', 'state': 'done', 'exit': 0},
            {'ts': '2026-02-01T10:02:00Z', 'phase': '3', 'state': 'running', 'exit': 0},
        ]))
        headers = self.start_admin(root)

        def post(repo):
            return self.request('POST', '/api/resume', headers, json.dumps({'repo': repo}))

        with (root / 'state/loop.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            status, _, page = post('owner/project')
            self.assertEqual(status, 200, page)
            self.assertEqual(json.loads(page), {'repo': 'owner/project', 'phases': '3 5'})
            marker = root / 'state/run-now/owner%2Fproject'
            self.assertEqual(marker.read_text().splitlines(), ['owner/project', 'phases=3 5', 'resume=1'])
            self.assertEqual(post('owner/project')[0], 200)
            self.assertEqual(marker.read_text().splitlines(), ['owner/project', 'phases=3 5', 'resume=1'])
            status, _, page = post('other/project')
            self.assertEqual(status, 409)
            self.assertIn('No interrupted run', page)
            self.assertEqual(self.request('POST', '/api/resume', body=json.dumps({'repo': 'owner/project'}))[0], 401)

    def test_run_now_starts_a_transient_run_immediately(self):
        root = self.db.parent
        self.enterContext(patch.dict('os.environ', XDG_CONFIG_HOME=str(root)))
        config = root / 'config/repos.txt'
        config.parent.mkdir()
        config.write_text('owner/project\n')
        headers = self.start_admin(root)

        def post(repo, auth=headers):
            return self.request('POST', '/api/run', auth, json.dumps({'repo': repo}))

        with patch('serve_review.run_now.start',
                   return_value={'repo': 'owner/project', 'unit': 'tokens-4-patches-run-owner-project-x'}) as start:
            self.assertEqual(post('owner/project')[0], 200)
            start.assert_called_once_with(root, config, 'owner/project')
            self.assertFalse((root / 'state/run-now').exists())
            inventory = json.loads(self.request(route='/api/inventory', headers=headers)[2])
            self.assertEqual(inventory['queued'], [])
            self.assertEqual(post('Owner/Project')[0], 200)
            self.assertEqual(start.call_count, 2)
            self.assertEqual(self.request('POST', '/api/run', body=json.dumps({'repo': 'owner/project'}))[0], 401)

            start.side_effect = run_now.StartError('That target is already running.')
            status, _, page = post('owner/project')
            self.assertEqual(status, 409)
            self.assertIn('already running', page)

            start.side_effect = run_now.StartError('systemd-run is not available on this host.', 503)
            status, _, page = post('owner/project')
            self.assertEqual(status, 503)
            self.assertIn('systemd-run', page)

    def test_run_now_rejects_targets_outside_the_pool(self):
        root = self.db.parent
        self.enterContext(patch.dict('os.environ', XDG_CONFIG_HOME=str(root)))
        (root / 'config').mkdir()
        (root / 'config/repos.txt').write_text('owner/project\n')
        headers = self.start_admin(root)
        status, _, page = self.request('POST', '/api/run', headers, json.dumps({'repo': 'nope/project'}))
        self.assertEqual(status, 409)
        self.assertIn('project pool', page)
        self.assertEqual(self.request('POST', '/api/run', headers, json.dumps({'repo': 'bad'}))[0], 409)


class SnapshotCacheTest(unittest.TestCase):
    def test_concurrent_readers_share_one_build(self):
        cache = SnapshotCache(ttl=30)
        started = threading.Event()
        release = threading.Event()
        calls = []
        results = []

        def load():
            calls.append(1)
            started.set()
            release.wait(2)
            return b'payload'

        first = threading.Thread(target=lambda: results.append(cache.get(load)))
        first.start()
        self.assertTrue(started.wait(2))
        waiting = [threading.Thread(target=lambda: results.append(cache.get(load))) for _ in range(4)]
        for thread in waiting:
            thread.start()
        release.set()
        for thread in [first, *waiting]:
            thread.join(2)
        self.assertEqual(results, [b'payload'] * 5)
        self.assertEqual(calls, [1])

    def test_value_is_reused_until_it_expires_or_is_invalidated(self):
        clock = [0.0]
        cache = SnapshotCache(ttl=5)
        values = iter((b'one', b'two'))
        with patch('snapshot_cache.monotonic', side_effect=lambda: clock[0]):
            self.assertEqual(cache.get(lambda: next(values)), b'one')
            clock[0] = 4.9
            self.assertEqual(cache.get(lambda: next(values)), b'one')
            cache.invalidate()
            self.assertEqual(cache.get(lambda: next(values)), b'two')

    def test_zero_ttl_always_rebuilds(self):
        cache = SnapshotCache(ttl=0)
        calls = []
        self.assertEqual(cache.get(lambda: calls.append(1) or b'one'), b'one')
        self.assertEqual(cache.get(lambda: calls.append(2) or b'two'), b'two')
        self.assertEqual(calls, [1, 2])

    def test_a_failed_build_is_not_cached(self):
        cache = SnapshotCache(ttl=30)
        with self.assertRaises(ValueError):
            cache.get(lambda: (_ for _ in ()).throw(ValueError('unavailable')))
        self.assertEqual(cache.get(lambda: b'payload'), b'payload')


if __name__ == '__main__':
    unittest.main()
