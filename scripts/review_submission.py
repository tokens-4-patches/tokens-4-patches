"""Operator-reviewed private GitHub submissions; a durable reservation prevents duplicate sends."""
import fcntl
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from urllib.error import HTTPError

import github_credential
from remediate import GHSA, github, repository
from repo_config import parse
from review_records import ledger, saved_findings


class ReviewError(ValueError):
    pass


def prepare(root, conn, repo, fid, mode):
    if not repository(repo) or mode not in ('report', 'advisory') or repo not in parse((root / 'config/repos.txt').read_text()):
        raise ReviewError('Select a listed project and a submission type.')
    key = f'{repo}#{fid}'
    previous = ledger(conn, 'submissions').get(key, {})
    if previous.get('status') not in (None, 'failed') or key in ledger(conn, 'reviews'):
        raise ReviewError('Check the saved review and submission state before sending.')
    matches = [r for r in saved_findings(root) if (r['repo'], r['id']) == (repo, fid)]
    if len(matches) != 1 or not matches[0]['verified'] or not matches[0].get('summary'):
        raise ReviewError('A unique, confirmed finding with a saved summary and validation evidence is required.')
    row = matches[0]
    description = '## Summary\n' + row['summary']
    if row.get('remediation idea'):
        description += '\n\n## Remediation idea\n' + row['remediation idea']
    payload = {'summary': row['title'][:1024], 'description': description}
    severity = row.get('severity', '').lower()
    if severity in ('low', 'medium', 'high', 'critical'):
        payload['severity'] = severity
    if mode == 'advisory':
        payload.update(vulnerabilities=[{'package': {'ecosystem': 'other', 'name': repo}}], start_private_fork=False)
    digest = hashlib.sha256(json.dumps([repo, fid, mode, payload], sort_keys=True).encode()).hexdigest()
    return {'payload': payload, 'digest': digest}


def put(conn, key, entry):
    conn.execute('INSERT INTO submissions (finding_key,data) VALUES (?,?) ON CONFLICT(finding_key) DO UPDATE SET data=excluded.data',
                 (key, json.dumps(entry)))


@contextmanager
def store(db):
    db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('CREATE TABLE IF NOT EXISTS submissions (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)')
        yield conn


def handle(root, db, action, body):
    repo, fid = body['repo'], body['id']
    if not repository(repo) or not isinstance(fid, str):
        raise ReviewError('Invalid finding.')
    key = f'{repo}#{fid}'
    with store(db) as conn:
        if action == 'preview':
            return prepare(root, conn, repo, fid, body['mode'])
        # The lock covers the network request as well as manual reconciliation.
        # A crash releases it, but leaves in_flight on disk for the operator.
        with db.with_name('advisories.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ReviewError('Another submission is in progress. Refresh before retrying.') from None
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                if action == 'reconcile':
                    entry = ledger(conn, 'submissions').get(key, {})
                    if entry.get('status') not in ('in_flight', 'uncertain'):
                        raise ReviewError('Only uncertain submissions can be reconciled.')
                    ghsa = body['advisory']
                    if not isinstance(ghsa, str) or ghsa and not GHSA.fullmatch(ghsa):
                        raise ReviewError('Enter a valid GitHub advisory ID.')
                    entry.update(status='submitted' if ghsa else 'failed', ghsa_id=ghsa, resolved_at=datetime.now(timezone.utc).isoformat())
                    put(conn, key, entry)
                    return {}
                mode = body['mode']
                preview = prepare(root, conn, repo, fid, mode)
                if preview['digest'] != body['digest']:
                    raise ReviewError('The finding changed. Preview it again before sending.')
                token = github_credential.worker_token()
                if not token:
                    raise ReviewError('Save a GitHub token before submitting.')
                entry = dict(repo=repo, finding=fid, method=mode, at=datetime.now(timezone.utc).isoformat(), status='in_flight')
                put(conn, key, entry)
            try:
                result = github(token, repo, '/security-advisories/reports' if mode == 'report' else '/security-advisories', preview['payload'])
                ghsa = result.get('ghsa_id') if isinstance(result, dict) else None
                if not isinstance(ghsa, str) or not GHSA.fullmatch(ghsa):
                    raise ValueError
                entry.update(status='submitted', ghsa_id=ghsa, url=f'https://github.com/{repo}/security/advisories/{ghsa}')
            except HTTPError as exc:
                entry.update(status='failed' if 400 <= exc.code < 500 and exc.code != 408 else 'uncertain', code=exc.code)
                exc.close()
            except (OSError, ValueError):
                entry.update(status='uncertain')
            with conn:
                put(conn, key, entry)
            return {'status': entry['status'], 'code': entry.get('code')}
