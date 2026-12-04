#!/usr/bin/env python3
"""Serve the private project dashboard, findings index and aggregate review counts."""

import argparse
import hmac
import json
import os
import secrets
import sqlite3
import tempfile
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template
import github_credential

from review_records import inventory, set_decision
from target_visibility import set_public


ASSETS = Path(__file__).resolve().parents[1] / 'review'
SECTIONS = {
    'reviews': ('Review decisions', {'irrelevant': 'Irrelevant'}),
    'submissions': ('Submissions', {
        'submitted': 'Submitted', 'in_flight': 'In progress',
        'uncertain': 'Submission uncertain', 'failed': 'Failed',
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


def make_server(db_path=None, port=8766, review_host=None, data_root=None, token=None):
    template = Template((ASSETS / 'index.html').read_text(encoding='utf-8'))
    stylesheet = (ASSETS / 'review.css').read_bytes()
    admin_page = Template((ASSETS / 'admin.html').read_text())
    admin_script = (ASSETS / 'desk.js').read_bytes()
    admin_css = (ASSETS / 'desk.css').read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status, body, media_type):
            self.send_response(status)
            self.send_header('Content-Type', media_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'self'; style-src-attr 'unsafe-inline'; font-src 'self' data:; script-src 'self'; connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)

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
            if self.path not in ('/api/review', '/api/visibility', '/api/github-token'):
                return self.respond(404, b'Page not found.', 'text/plain')
            if not self.authorized():
                return
            try:
                length = int(self.headers.get('Content-Length', 0))
                if not 0 < length <= 4096 or self.headers.get_content_type() != 'application/json':
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if self.path == '/api/github-token':
                    github_credential.store(body['token'])
                elif self.path == '/api/visibility':
                    set_public(data_root / 'config/repos.txt', body['repo'], body['public'])
                else:
                    set_decision(data_root, db_path, body['repo'], body['id'], body['decision'])
            except (KeyError, TypeError, ValueError):
                if self.path == '/api/github-token':
                    return self.respond(400, b'Enter a GitHub token of 16 to 512 characters without spaces.', 'text/plain')
                return self.respond(409, b'Change rejected. Refresh the list and check the current state.', 'text/plain')
            except (OSError, sqlite3.Error):
                return self.respond(503, b'The decision could not be saved.', 'text/plain')
            self.respond(200, b'{}', 'application/json')

        def do_GET(self):
            if not self.valid_host():
                return
            path = self.path.partition('?')[0]
            if path == '/api/inventory' and data_root is not None:
                if not self.authorized():
                    return
                try:
                    records = inventory(data_root, db_path)
                    records['github_token_saved'] = github_credential.path().is_file()
                    payload = json.dumps(records).encode()
                except (OSError, ValueError, sqlite3.Error):
                    return self.respond(503, b'Could not read the saved projects and findings.', 'text/plain')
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

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.allowed_hosts = {f'{host}:{server.server_port}' for host in ('127.0.0.1', 'localhost')}
    if review_host:
        server.allowed_hosts.add(review_host)
    return server


def main():
    from service_ready import notify_listening

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, help='Findings database or consistent snapshot (optional)')
    parser.add_argument('--data-root', type=Path, help='Enable the private dashboard for this project data root')
    parser.add_argument('--port', type=int, default=8766)
    args = parser.parse_args()
    root = args.data_root.resolve() if args.data_root else None
    db = args.db.resolve() if args.db else None
    if root and db is None:
        db = root / 'state/findings.sqlite3'
    with make_server(db, args.port, os.environ.get('T4P_REVIEW_HOST'), root, admin_token() if root else None) as server:
        print(f'Findings review: http://127.0.0.1:{server.server_port}/', flush=True)
        notify_listening(server)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
