"""Operator-reviewed private GitHub submissions; a durable reservation prevents duplicate sends."""
import argparse
import fcntl
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError

import finding_discussion
import github_credential
import github_rate
import scan_config
import schedule_config
import security_route
from remediate import GHSA, github, repository
from repo_config import parse
from review_records import ledger, saved_findings
from target_visibility import atomic_text


class ReviewError(ValueError):
    pass


RETRY_AFTER = timedelta(hours=6)
SEVERITY_RANK = {'info': 0, 'low': 1, 'medium': 2, 'high': 3, 'critical': 4}
CONFIDENCE_RANK = {'low': 0, 'medium': 1, 'high': 2, 'confirmed': 3}


def meets_threshold(row, min_severity, min_confidence):
    """Whether an automatic cycle should submit this finding.

    Missing or unrecognised ratings stay below every threshold. A finding with
    a low saved confidence is not promoted just because validation evidence
    exists; the saved rating is the operator's stated sensitivity.
    """
    severity = str(row.get('severity') or '').strip().lower()
    confidence = str(row.get('confidence') or '').strip().lower()
    return (severity in SEVERITY_RANK and confidence in CONFIDENCE_RANK
            and SEVERITY_RANK[severity] >= SEVERITY_RANK[min_severity]
            and CONFIDENCE_RANK[confidence] >= CONFIDENCE_RANK[min_confidence])


def prepare(root, conn, repo, fid, mode, manual=False):
    if not repository(repo) or mode not in ('report', 'advisory') or repo not in parse((root / 'config/repos.txt').read_text()):
        raise ReviewError('Select a listed project and a submission type.')
    key = f'{repo}#{fid}'
    previous = ledger(conn, 'submissions').get(key, {})
    if previous.get('status') not in (None, 'failed', 'blocked') or key in ledger(conn, 'reviews'):
        raise ReviewError('Check the saved review and submission state before sending.')
    matches = [r for r in saved_findings(root) if (r['repo'], r['id']) == (repo, fid)]
    if len(matches) != 1 or not matches[0]['verified'] or not matches[0].get('summary'):
        raise ReviewError('A unique, confirmed finding with a saved summary and validation evidence is required.')
    if manual:
        finding_discussion.overlay_rows(root, matches)
    row = matches[0]
    prefix = '> Manually reviewed and submitted by a maintainer.\n\n' if manual else ''
    description = prefix + '## Summary\n' + row['summary']
    if row.get('remediation'):
        description += '\n\n## Remediation idea\n' + row['remediation']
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
    github_rate.configure(Path(root) / 'state')
    repo, fid = body['repo'], body['id']
    if not repository(repo) or not isinstance(fid, str):
        raise ReviewError('Invalid finding.')
    manual = body.get('manual', False)
    if type(manual) is not bool:
        raise ReviewError('Invalid review state.')
    key = f'{repo}#{fid}'
    with store(db) as conn:
        if action == 'preview':
            return prepare(root, conn, repo, fid, body['mode'], manual)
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
                preview = prepare(root, conn, repo, fid, mode, manual)
                if preview['digest'] != body['digest']:
                    raise ReviewError('The finding changed. Preview it again before sending.')
                token = github_credential.worker_token()
                if not token:
                    raise ReviewError('Save a GitHub token before submitting.')
                entry = dict(repo=repo, finding=fid, method=mode, manual=manual,
                             at=datetime.now(timezone.utc).isoformat(), status='in_flight')
                put(conn, key, entry)
            try:
                result = github(token, repo, '/security-advisories/reports' if mode == 'report' else '/security-advisories', preview['payload'])
                ghsa = result.get('ghsa_id') if isinstance(result, dict) else None
                if not isinstance(ghsa, str) or not GHSA.fullmatch(ghsa):
                    raise ValueError
                entry.update(status='submitted', ghsa_id=ghsa, url=f'https://github.com/{repo}/security/advisories/{ghsa}')
            except HTTPError as exc:
                code = exc.code
                try:
                    detail = exc.read(4096).decode('utf-8', errors='replace').lower()
                except (OSError, ValueError):
                    detail = ''
                finally:
                    exc.close()
                if code == 403 and 'private vulnerability reporting' in detail:
                    entry.update(status='blocked', code=code,
                                 blocked_reason='private_vulnerability_reporting_disabled')
                    blocked_route(token, repo, entry)
                else:
                    entry.update(status='failed' if 400 <= code < 500 and code != 408 else 'uncertain',
                                 code=code)
            except (OSError, ValueError):
                entry.update(status='uncertain')
            with conn:
                put(conn, key, entry)
            return {'status': entry['status'], 'code': entry.get('code'),
                    'reason': entry.get('blocked_reason'),
                    'issue_url': entry.get('issue_url'), 'policy_url': entry.get('policy_url')}


def blocked_route(token, repo, entry):
    """Record the repository's actual reporting channel after a PVR rejection."""
    try:
        route = security_route.inspect(token, repo)
    except HTTPError as exc:
        exc.close()
        entry['route'] = 'lookup_failed'
        return
    except (OSError, ValueError):
        entry['route'] = 'lookup_failed'
        return
    status = route.get('status')
    entry['route'] = status
    if status == 'policy':
        entry['blocked_reason'] = 'security_policy'
        entry['policy_path'] = route.get('policy_path')
        entry['policy_url'] = route.get('policy_url')
    elif status == 'public_notice':
        try:
            issue = security_route.notify(token, repo, route)
        except HTTPError as exc:
            exc.close()
            entry.update(blocked_reason='public_notice_failed', route='public_notice')
            return
        except (OSError, ValueError):
            entry.update(blocked_reason='public_notice_failed', route='public_notice')
            return
        if issue:
            entry.update(blocked_reason='private_vulnerability_reporting_disabled',
                         issue_url=issue['url'], issue_number=issue['number'])
        else:
            entry['blocked_reason'] = 'no_public_reporting_channel'
    elif status == 'no_channel':
        entry['blocked_reason'] = 'no_public_reporting_channel'
    elif status == 'private_reporting':
        entry['blocked_reason'] = 'private_vulnerability_reporting_changed'
    else:
        entry['blocked_reason'] = 'private_vulnerability_reporting_disabled'


def pending_retry(entry, now):
    """A definite rejection is not retried for six hours; it may need an operator's attention."""
    if entry.get('status') == 'blocked':
        return True
    if entry.get('status') != 'failed':
        return False
    try:
        return now - datetime.fromisoformat(str(entry.get('at', '')).replace('Z', '+00:00')) < RETRY_AFTER
    except (TypeError, ValueError):
        return False


def automatic(root, db, mode, limit, dry_run=False):
    """Run the post-cycle submission step on the reviewed path.

    Preview mode saves what an operator would see before sending. Live mode
    sends that same content through the same reservation as the dashboard.
    """
    if mode not in ('report', 'advisory') or type(limit) is not int or not 1 <= limit <= 10:
        raise ReviewError('Invalid automatic submission settings.')
    try:
        pool = parse((root / 'config/repos.txt').read_text(encoding='utf-8'))
        targets = scan_config.load(scan_config.default_path(root / 'config/repos.txt'))['targets']
    except (OSError, UnicodeError, ValueError) as exc:
        raise ReviewError('The target list or scan overrides could not be read; nothing was prepared.') from exc
    settings = schedule_config.load(root / 'config/schedule.json')
    # The global switch is enforced here as well as by the runner, so a direct
    # call cannot turn a target override into a live submission. A dry run only
    # writes previews, so it stays available while submission is disabled.
    if not dry_run and not settings['submit_advisories']:
        raise ReviewError('GitHub submission is disabled in the scanner settings.')
    min_severity, min_confidence = settings['advisory_min_severity'], settings['advisory_min_confidence']
    excluded = {repo for repo, item in targets.items() if item.get('exclude_from_auto_submit')}
    with store(db) as conn:
        previous = ledger(conn, 'submissions')
    result = {'previewed': [], 'submitted': [], 'failed': [], 'uncertain': []}
    previews = root / 'state/advisories'
    now = datetime.now(timezone.utc)
    attempts = 0
    for row in sorted(saved_findings(root), key=lambda row: (row['repo'], row['id'])):
        repo, fid = row['repo'], row['id']
        key = f'{repo}#{fid}'
        if (repo not in pool or repo in excluded or not row['verified'] or attempts >= limit
                or not meets_threshold(row, min_severity, min_confidence)
                or pending_retry(previous.get(key, {}), now)):
            continue
        try:
            preview = handle(root, db, 'preview', {'repo': repo, 'id': fid, 'mode': mode})
        except ReviewError:
            continue
        attempts += 1
        if dry_run:
            previews.mkdir(parents=True, exist_ok=True)
            record = {'repo': repo, 'finding': fid, 'mode': mode, **preview}
            atomic_text(previews / f"{repo.replace('/', '-')}--{fid}.json", json.dumps(record, indent=2, sort_keys=True) + '\n')
            result['previewed'].append(key)
            continue
        outcome = handle(root, db, 'send', {'repo': repo, 'id': fid, 'mode': mode, 'digest': preview['digest']})
        result[outcome['status']].append(key)
    return result


def main():
    parser = argparse.ArgumentParser(description='Prepare or send eligible findings for one scanner cycle.')
    parser.add_argument('--data-root', type=Path, required=True)
    parser.add_argument('--db', type=Path, help='findings database (defaults to the data root)')
    parser.add_argument('--mode', choices=('report', 'advisory'), default='report')
    parser.add_argument('--limit', type=int, default=1)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    root = args.data_root.resolve()
    try:
        result = automatic(root, (args.db or root / 'state/findings.sqlite3').resolve(), args.mode, args.limit, args.dry_run)
    except (ReviewError, OSError, sqlite3.Error) as exc:
        parser.exit(2, f'Automatic submission did not run: {exc}\n')
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
