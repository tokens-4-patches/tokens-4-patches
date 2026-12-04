#!/usr/bin/env python3
"""Serve review and submission counts from a read-only findings database."""

import argparse
import os
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template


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


def make_server(db_path=None, port=8766, review_host=None):
    template = Template((ASSETS / 'index.html').read_text(encoding='utf-8'))
    stylesheet = (ASSETS / 'review.css').read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status, body, media_type):
            self.send_response(status)
            self.send_header('Content-Type', media_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)

        def do_GET(self):
            hosts = self.headers.get_all('Host', [])
            if len(hosts) != 1 or hosts[0] not in self.server.allowed_hosts:
                self.respond(403, b'Local requests only.', 'text/plain')
            elif self.path == '/review.css':
                self.respond(200, stylesheet, 'text/css; charset=utf-8')
            elif self.path in ('/', '/findings.html'):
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
    parser.add_argument('--port', type=int, default=8766)
    args = parser.parse_args()
    with make_server(args.db, args.port, os.environ.get('T4P_REVIEW_HOST')) as server:
        print(f'Findings review: http://127.0.0.1:{server.server_port}/', flush=True)
        notify_listening(server)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
