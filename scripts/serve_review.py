#!/usr/bin/env python3
"""Serve the private project dashboard, findings index and aggregate review counts."""

import argparse
import hmac
import json
import logging
import os
import secrets
import sqlite3
import sys
import tempfile
import threading
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template
from time import monotonic
from urllib.parse import parse_qs
import finding_discussion
import github_credential
import github_rate
import github_sync
import model_catalog
import model_config
import providers
import relations

from review_records import inventory, saved_findings, set_decision, set_decisions
from serve_dashboard import STATUSES as PATCH_STATUSES
from serve_status import public_cycle, usage_status
from target_visibility import change_pool, set_public
from remediate import GHSA, repository
from repo_config import normalize, parse
import review_submission
import report_stages
import run_now
import scan_request
import scan_resume
import target_purge
import opencode_go_usage
import patch_retry
import zai_usage
from snapshot_cache import SnapshotCache


ASSETS = Path(__file__).resolve().parents[1] / 'review'
DOCKER_SOCKET = '/var/run/docker.sock'
LOG = logging.getLogger(__name__)
SUBMISSION_ROUTES = frozenset({'/api/submission/preview', '/api/submission/send', '/api/submission/reconcile'})
FINDING_ROUTES = frozenset({'/api/finding/ask', '/api/finding/apply'})
WRITE_ROUTES = SUBMISSION_ROUTES | FINDING_ROUTES | {
    '/api/review', '/api/review/batch', '/api/visibility', '/api/github-token', '/api/targets', '/api/patch-model',
    '/api/scan-model', '/api/model-policy', '/api/provider-policy', '/api/provider-keys', '/api/provider-billing',
    '/api/report-stages', '/api/run', '/api/resume', '/api/patch-retry', '/api/relations',
}
API_ROUTES = WRITE_ROUTES | {'/api/inventory', '/api/models', '/api/finding/discussion'}
SECTIONS = {
    'reviews': ('Review decisions', {'irrelevant': 'Dismissed'}),
    'submissions': ('Submissions', {
        'submitted': 'Submitted', 'in_flight': 'In progress',
        'uncertain': 'Submission uncertain', 'failed': 'Failed', 'blocked': 'Blocked',
    }),
}


def read_counts(path):
    counts = {}
    if path is None or not path.exists():
        return counts
    # Respect SQLite locking and WAL snapshots when reading a live deployment.
    uri = path.resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        tables = {name for name, in db.execute(
            "SELECT name FROM pragma_table_list WHERE schema='main' AND type='table'"
        )}
        if not tables.intersection(SECTIONS) and tables - {'sqlite_schema'}:
            raise ValueError('Unsupported schema')
        for table, (_, labels) in SECTIONS.items():
            if table not in tables:
                continue
            # Only fixed table names and bound enum values enter this query.
            # No finding key, arbitrary JSON field or unrecognized status is returned.
            options = ', '.join('?' for _ in labels)
            rows = db.execute(f'''
                SELECT CASE WHEN json_valid(data) THEN
                    CASE WHEN json_extract(data, '$.status') IN ({options})
                         THEN json_extract(data, '$.status') END
                END AS bucket, count(*) FROM main.{table} GROUP BY bucket
            ''', tuple(labels))
            counts[table] = dict(rows)
    return counts


def _models_body(body):
    """Accept both the old single ``model`` field and the ordered ``models``."""
    if not isinstance(body, dict) or not ({'models', 'model'} & set(body)):
        raise ValueError('Missing model chain')
    value = body.get('models', body.get('model'))
    if value is None or isinstance(value, (bool, int, float)):
        raise ValueError('Invalid model chain')
    return model_config.normalize_chain(value)


PATCH_ACTIVE_STATUSES = PATCH_STATUSES - {"pull_request_merged", "pull_request_closed", "advisory_closed"}


def patch_jobs(directory, limit=50):
    """Recent private patch jobs the worker is still preparing or watching."""
    if directory is None:
        return []
    jobs = []
    try:
        entries = sorted(Path(directory).iterdir(), key=lambda path: path.name)
    except OSError:
        return []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        path = entry / "job.json"
        try:
            if path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as source:
                raw = source.read(64 * 1024 + 1)
            if len(raw) > 64 * 1024:
                continue
            job = json.loads(raw)
            status = job.get("status") if isinstance(job, dict) else None
            repo, ghsa = job.get("repo"), job.get("ghsa")
            if (not isinstance(status, str) or status not in PATCH_ACTIVE_STATUSES
                    or not repository(repo) or not isinstance(ghsa, str) or not GHSA.fullmatch(ghsa)):
                continue
            item = {"job": entry.name, "repo": repo, "ghsa": ghsa, "status": status,
                    "updated_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
                    .replace(microsecond=0).isoformat().replace("+00:00", "Z")}
            step = job.get("step")
            if isinstance(step, str) and step:
                item["step"] = step[:500]
            url = job.get("url")
            if isinstance(url, str) and url.startswith("https://github.com/"):
                item["url"] = url
            revision = job.get("revision")
            if type(revision) is int and revision >= 0:
                item["revision"] = revision
            jobs.append(item)
        except (OSError, ValueError, UnicodeError):
            continue
    jobs.sort(key=lambda item: item["updated_at"], reverse=True)
    return jobs[:limit]


def finding_row(root, repo, fid):
    """Return the unique inventory row a discussion request names."""
    matches = [row for row in saved_findings(root) if (row['repo'], row['id']) == (repo, fid)]
    if len(matches) != 1:
        raise finding_discussion.DiscussionError('Unknown or ambiguous finding.')
    finding_discussion.overlay_rows(root, matches)
    return matches[0]


def start_github_sync(db, stop):
    """Keep the advisory cache current while the private review service runs.

    The table is the only thing the findings page reads, so a published or
    closed advisory must be picked up even after its patch job has stopped.
    """
    def poll():
        while not stop.is_set():
            try:
                github_sync.sync_once(db, github_credential.worker_token())
            except (OSError, ValueError, sqlite3.Error) as exc:
                LOG.warning('GitHub advisory sync unavailable: %s', exc)
            if stop.wait(github_sync.WORKER_INTERVAL):
                break
    threading.Thread(target=poll, name='github-sync', daemon=True).start()


def render_summary(counts):
    sections = []
    for table, (title, labels) in SECTIONS.items():
        buckets = counts.get(table, {})
        if not buckets:
            continue
        rows = ''.join(
            f'<tr><th scope="row">{label}</th><td>{buckets[key]}</td></tr>'
            for key, label in (*labels.items(), (None, 'Other or unknown')) if key in buckets
        )
        sections.append(f'<table><caption>{title}</caption>'
                        '<thead><tr><th scope="col">Status</th><th scope="col">Records</th></tr></thead>'
                        f'<tbody>{rows}</tbody></table>')
    return ''.join(sections) or ('<h2>No review records</h2><p>To view counts, start the server '
                                 'with <code>--db</code> and the path to a findings database.</p>')


def admin_token():
    if os.environ.get('ADMIN_TOKEN'):
        return os.environ['ADMIN_TOKEN']
    directory = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'tokens-4-patches'
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = directory / 'admin.token'
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=directory, mode='w') as tmp:
            tmp.write(secrets.token_urlsafe(32) + '\n')
            tmp.flush()
            try:
                os.link(tmp.name, path)
            except FileExistsError:
                pass
    token = path.read_text().strip()
    if not token:
        raise ValueError('Empty admin token')
    return token


class ReviewServer(ThreadingHTTPServer):
    """Threaded server that treats a client hanging up as ordinary traffic."""

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if isinstance(error, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def make_server(db_path=None, port=8766, review_host=None, data_root=None, token=None, jobs=None, catalog=None,
                inventory_ttl=3.0):
    template = Template((ASSETS / 'index.html').read_text(encoding='utf-8'))
    stylesheet = (ASSETS / 'review.css').read_bytes()
    admin_page = Template((ASSETS / 'admin.html').read_text())
    admin_script = (ASSETS / 'desk.js').read_bytes()
    admin_css = (ASSETS / 'desk.css').read_bytes()
    inventory_cache = SnapshotCache(inventory_ttl)
    usage_cache = SnapshotCache(inventory_ttl)

    class Handler(BaseHTTPRequestHandler):
        def parse_request(self):
            self.started_at = monotonic()
            self.request_id = secrets.token_hex(8)
            return super().parse_request()

        def log_message(self, *args):
            pass

        def log_request(self, code, size='-'):
            path = getattr(self, 'path', '').partition('?')[0]
            method = self.command
            if method == 'POST' or (path in API_ROUTES and code >= 400):
                level = logging.ERROR if code >= 500 else logging.WARNING if code >= 400 else logging.INFO
                LOG.log(level, 'admin.request id=%s method=%s route=%s status=%s duration_ms=%.1f',
                        self.request_id, method if method in ('GET', 'HEAD', 'POST') else 'other',
                        path if path in API_ROUTES else 'unknown', code, (monotonic() - self.started_at) * 1000)

        def respond(self, status, body, media_type):
            if self.command == 'POST' and status < 400:
                # A successful change must be visible to the next inventory read.
                inventory_cache.invalidate()
                usage_cache.invalidate()
            self.send_response(status)
            self.send_header('X-Request-ID', self.request_id)
            self.send_header('Content-Type', media_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'self'; style-src-attr 'unsafe-inline'; font-src 'self' data:; script-src 'self'; connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
            try:
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # The browser or proxy abandoned a slow response. Both peers
                # already know; do not turn a normal disconnect into a traceback.
                self.close_connection = True

        def valid_host(self):
            hosts = self.headers.get_all('Host', [])
            if len(hosts) != 1 or hosts[0] not in self.server.allowed_hosts:
                self.respond(403, b'Local requests only.', 'text/plain')
                return False
            return True

        def authorized(self):
            supplied = self.headers.get('X-Admin-Token', '')
            if not token or not supplied or not hmac.compare_digest(supplied.encode(), token.encode()):
                self.respond(401, b'Admin token required.', 'text/plain')
                return False
            return True

        def do_POST(self):
            if not self.valid_host():
                return
            if data_root is None:
                return self.respond(501, b'This summary is read-only.', 'text/plain')
            if self.path not in WRITE_ROUTES:
                return self.respond(404, b'Page not found.', 'text/plain')
            if not self.authorized():
                return
            body = None
            try:
                length = int(self.headers.get('Content-Length', 0))
                if not 0 < length <= 64 * 1024 or self.headers.get_content_type() != 'application/json':
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                config = data_root / 'config/repos.txt'
                if self.path in SUBMISSION_ROUTES:
                    try:
                        result = review_submission.handle(data_root, db_path, self.path.rsplit('/', 1)[1], body)
                    except review_submission.ReviewError as exc:
                        return self.respond(409, str(exc).encode(), 'text/plain')
                    return self.respond(200, json.dumps(result).encode(), 'application/json')
                if self.path in FINDING_ROUTES:
                    try:
                        row = finding_row(data_root, body['repo'], body['id'])
                        if self.path == '/api/finding/ask':
                            result = finding_discussion.ask(data_root, row, body.get('question'), body.get('models'))
                        else:
                            result = finding_discussion.apply_latest(data_root, row)
                    except finding_discussion.AgentUnavailable as exc:
                        return self.respond(503, str(exc).encode(), 'text/plain')
                    except finding_discussion.DiscussionError as exc:
                        return self.respond(409, str(exc).encode(), 'text/plain')
                    return self.respond(200, json.dumps(result).encode(), 'application/json')
                if self.path == '/api/report-stages':
                    report_stages.set_setting(config.parent, body['repo'], body['field'], body['value'])
                elif self.path == '/api/github-token':
                    github_credential.store(body['token'])
                elif self.path == '/api/targets':
                    if body['action'] == 'delete':
                        result = target_purge.purge(data_root, db_path, body['repo'], jobs)
                        return self.respond(200, json.dumps({'removed': result}).encode(), 'application/json')
                    repo = normalize(body['repo'])
                    if change_pool(config, repo, body['action']):
                        # New targets start with automatic advisory submission
                        # off; a restored target keeps what it had before.
                        report_stages.set_setting(config.parent, repo, 'submit_advisories', False)
                elif self.path == '/api/run':
                    result = run_now.start(data_root, config, body['repo'])
                    return self.respond(200, json.dumps(result).encode(), 'application/json')
                elif self.path == '/api/resume':
                    repo, phases, _ = scan_resume.queue(data_root, body['repo'])
                    return self.respond(200, json.dumps({'repo': repo, 'phases': phases}).encode(), 'application/json')
                elif self.path == '/api/patch-model':
                    repo = body['repo']
                    if repo is not None and (not isinstance(repo, str) or repo not in parse(config.read_text())):
                        raise ValueError
                    model_config.save(model_config.patch_model_path(repo), _models_body(body), root=data_root)
                elif self.path == '/api/scan-model':
                    model_config.save(data_root / 'config/model.txt', _models_body(body), root=data_root)
                elif self.path in ('/api/model-policy', '/api/provider-policy'):
                    if not isinstance(body, dict):
                        raise ValueError('Choose allowed entrypoints and fallback models.')
                    options = {}
                    if 'allowed_providers' in body:
                        options['allowed_providers'] = body['allowed_providers']
                    if 'fallback_models' in body:
                        options['fallback_models'] = body['fallback_models']
                    if not options:
                        raise ValueError('Choose allowed entrypoints or fallback models.')
                    model_config.save_policy(data_root, **options)
                elif self.path == '/api/provider-keys':
                    providers.store(data_root, body['provider'], body['key'])
                elif self.path == '/api/provider-billing':
                    providers.store_billing(data_root, body['provider'], body.get('plan'),
                                            body.get('monthly_price_usd'), body.get('monthly_tokens'))
                elif self.path == '/api/patch-retry':
                    result = patch_retry.request(jobs, body['repo'], body['ghsa'])
                    return self.respond(200, json.dumps(result).encode(), 'application/json')
                elif self.path == '/api/review/batch':
                    result = set_decisions(data_root, db_path, body['items'], body['decision'])
                    return self.respond(200, json.dumps(result).encode(), 'application/json')
                elif self.path == '/api/visibility':
                    set_public(config, body['repo'], body['public'])
                elif self.path == '/api/relations':
                    relation_path = relations.default_path(config)
                    action = body.get('action')
                    if action == 'save':
                        edge = relations.save_edge(relation_path, body['edge'])
                        return self.respond(200, json.dumps({'edge': edge}).encode(), 'application/json')
                    if action == 'delete':
                        relations.delete_edge(relation_path, body['from'], body['to'],
                                              suppress=body.get('source') == 'inferred')
                        return self.respond(200, b'{}', 'application/json')
                    if action == 'infer':
                        repo = normalize(body['repo'])
                        snapshot = data_root / 'targets' / relations.safe_name(repo)
                        if not snapshot.is_dir():
                            snapshot = data_root / 'runs' / relations.safe_name(repo) / 'src'
                        if not snapshot.is_dir():
                            raise ValueError('Run the target once before refreshing inferred relations.')
                        result = relations.resolve(relation_path, data_root, repo, snapshot=snapshot)
                        return self.respond(200, json.dumps(result).encode(), 'application/json')
                    raise ValueError('Unknown relation action.')
                else:
                    set_decision(data_root, db_path, body['repo'], body['id'], body['decision'])
            except run_now.StartError as exc:
                return self.respond(exc.status, str(exc).encode(), 'text/plain')
            except patch_retry.RetryError as exc:
                return self.respond(409, str(exc).encode(), 'text/plain')
            except (target_purge.PurgeError, scan_request.RequestError) as exc:
                return self.respond(409, str(exc).encode(), 'text/plain')
            except (KeyError, TypeError, ValueError) as exc:
                if self.path == '/api/github-token':
                    return self.respond(400, b'Enter a GitHub token of 16 to 512 characters without spaces.', 'text/plain')
                if self.path == '/api/targets':
                    return self.respond(400, b'Enter owner/name or a GitHub repository URL.', 'text/plain')
                if self.path in ('/api/model-policy', '/api/provider-policy'):
                    message = str(exc) if isinstance(exc, model_config.ModelPolicyError) else 'Choose allowed entrypoints and subscription-only fallback models.'
                    return self.respond(400, message.encode(), 'text/plain')
                if self.path in ('/api/patch-model', '/api/scan-model'):
                    if isinstance(exc, model_config.ModelPolicyError):
                        return self.respond(400, str(exc).encode(), 'text/plain')
                    return self.respond(400, b'Use entrypoint/model, for example openrouter/author/model, zai-coding-plan/glm-5.4 or opencode-go/deepseek-v4.1-flash, or clear the list to inherit.', 'text/plain')
                if self.path == '/api/provider-keys':
                    return self.respond(400, b'Enter an API key of 8 to 512 characters without whitespace.', 'text/plain')
                if self.path == '/api/provider-billing':
                    return self.respond(400, b'Choose a subscription plan for this entrypoint, or clear it.', 'text/plain')
                if self.path == '/api/relations':
                    return self.respond(400, b'Enter a related owner/name and a valid relation, or refresh inferred edges after a run.', 'text/plain')
                return self.respond(409, b'Change rejected. Refresh the list and check the current state.', 'text/plain')
            except (OSError, sqlite3.Error):
                if isinstance(body, dict) and self.path == '/api/targets' and body.get('action') == 'delete':
                    return self.respond(503, b'The target could not be fully deleted. Check the data root and try again.', 'text/plain')
                return self.respond(503, b'The decision could not be saved.', 'text/plain')
            self.respond(200, b'{}', 'application/json')

        def do_GET(self):
            if not self.valid_host():
                return
            path = self.path.partition('?')[0]
            if path == '/api/finding/discussion' and data_root is not None:
                if not self.authorized():
                    return
                query = parse_qs(self.path.partition('?')[2])
                try:
                    row = finding_row(data_root, query.get('repo', [''])[0], query.get('id', [''])[0])
                    result = finding_discussion.view(data_root, row)
                except finding_discussion.DiscussionError as exc:
                    return self.respond(404, str(exc).encode(), 'text/plain')
                except (OSError, ValueError, sqlite3.Error):
                    return self.respond(503, b'Could not read the finding discussion.', 'text/plain')
                self.respond(200, json.dumps(result).encode(), 'application/json')
            elif path == '/api/inventory' and data_root is not None:
                if not self.authorized():
                    return

                def build():
                    records = inventory(data_root, db_path, jobs)
                    try:
                        stages = report_stages.profile(data_root / 'config')
                    except (ValueError, OSError):
                        stages = None
                    if stages is not None:
                        # The scheduler runs in this same service session, so its
                        # view of the Docker socket matches what this process has.
                        stages['service'] = public_cycle(data_root / 'state', None)['status']
                        stages['docker'] = os.access(DOCKER_SOCKET, os.R_OK | os.W_OK)
                    records['stages'] = stages
                    records['queued'] = scan_request.pending(data_root / 'state')
                    records['github_token_preview'] = github_credential.preview()
                    records['github_token_saved'] = records['github_token_preview'] is not None
                    try:
                        records['github_rate'] = github_rate.snapshot(
                            github_credential.worker_token(), data_root / 'state', refresh=False)
                    except (OSError, ValueError):
                        records['github_rate'] = {'source': 'unavailable', 'resources': {}}
                    records['zai_usage'] = zai_usage.read_snapshot(data_root)
                    records['opencode_go_usage'] = opencode_go_usage.read_snapshot(data_root)
                    records['providers'] = providers.status(data_root)
                    records['provider_billing'] = providers.billing(data_root)
                    records['model_policy'] = model_config.describe_policy(data_root)
                    records['patch_jobs'] = patch_jobs(jobs)
                    return json.dumps(records).encode()

                try:
                    payload = inventory_cache.get(build)
                except (OSError, ValueError, sqlite3.Error):
                    return self.respond(503, b'Could not read the saved projects and findings.', 'text/plain')
                self.respond(200, payload, 'application/json')
            elif path == '/api/models' and data_root is not None:
                if not self.authorized():
                    return
                # Only the scanner service holds provider keys, so it keeps this
                # cache current; the review service just reads it.
                models = catalog.snapshot() if catalog is not None else model_catalog.read_snapshot(data_root)
                self.respond(200, json.dumps(models).encode(), 'application/json')
            elif path == '/usage.json' and data_root is not None:
                def build_usage():
                    opencode = data_root / 'state/opencode-v1/data/opencode/opencode.db'
                    usage = usage_status(data_root / 'runs', opencode, data_root / 'state', jobs)
                    return json.dumps(usage).encode()

                try:
                    payload = usage_cache.get(build_usage)
                except (OSError, ValueError, sqlite3.Error):
                    return self.respond(503, b'Usage is unavailable.', 'text/plain')
                self.respond(200, payload, 'application/json')
            elif path in ('/', '/findings', '/findings.html') and data_root is not None:
                heading = 'Admin dashboard' if path == '/' else 'Findings'
                self.respond(200, admin_page.substitute(heading=heading).encode(), 'text/html; charset=utf-8')
            elif path == '/desk.js':
                self.respond(200, admin_script, 'text/javascript; charset=utf-8')
            elif path == '/desk.css':
                self.respond(200, admin_css, 'text/css; charset=utf-8')
            elif path == '/review.css':
                self.respond(200, stylesheet, 'text/css; charset=utf-8')
            elif path in ('/', '/findings.html', '/summary'):
                try:
                    summary = render_summary(read_counts(db_path))
                    status = 200
                except (OSError, sqlite3.Error, ValueError):
                    summary = ('<h2>Database unavailable</h2><p>Use a readable findings database '
                               'with the findings review or submission table.</p>')
                    status = 503
                self.respond(status, template.substitute(summary=summary).encode(), 'text/html; charset=utf-8')
            else:
                self.respond(404, b'Page not found.', 'text/plain')

        do_HEAD = do_GET

    server = ReviewServer(('127.0.0.1', port), Handler)
    server.allowed_hosts = {f'{host}:{server.server_port}' for host in ('127.0.0.1', 'localhost')}
    if review_host:
        server.allowed_hosts.add(review_host)
    return server


def main():
    from service_ready import notify_listening

    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, help='Findings database or consistent snapshot (optional)')
    parser.add_argument('--data-root', type=Path, help='Enable the private dashboard for this project data root')
    parser.add_argument('--jobs', type=Path, help='Remediation worker state directory')
    parser.add_argument('--port', type=int, default=8766)
    args = parser.parse_args()
    root = args.data_root.resolve() if args.data_root else None
    db = args.db.resolve() if args.db else None
    if root and db is None:
        db = root / 'state/findings.sqlite3'
    with make_server(db, args.port, os.environ.get('T4P_REVIEW_HOST'), root, admin_token() if root else None, args.jobs) as server:
        print(f'Findings review: http://127.0.0.1:{server.server_port}/', flush=True)
        notify_listening(server)
        stop = threading.Event()
        if root is not None and db is not None:
            start_github_sync(db, stop)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()


if __name__ == '__main__':
    main()
