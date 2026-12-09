#!/usr/bin/env python3
"""Serve the local, read-only remediation dashboard."""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import stat
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from remediate import GHSA, repository


ASSETS = Path(__file__).resolve().parent.parent / "dashboard"
PAGES = {
    "/": "index.html",
    "/guide/": "guide.html",
}
STATIC = {
    "/dashboard.css": ("dashboard.css", "text/css"),
    "/status.js": ("status.js", "text/javascript"),
}
STEPS = {
    "preparing": {"Checking the advisory", "Investigating the tracked source", "Preparing the Git commit",
                  "Commit saved; ready to publish"},
    "proposal_ready": {"Revised from maintainer feedback"},
    "retry_requested": {"Waiting for the patch worker to retry."},
    "revising": {"Applying maintainer feedback"},
    "revision_failed": {"The previous proposal was kept.",
                        "The revised proposal is saved, but the draft PR was not updated."},
    "pull_request_opened": {"Waiting to update the private draft PR", "Updated from maintainer feedback"},
    "pull_request_merged": set(),
    "pull_request_closed": set(),
    "advisory_closed": set(),
    "publishing": {"Creating the private patch branch", "Opening the private draft PR",
                   "Updating the private draft PR"},
}
STATUSES = {*STEPS, "proposal_ready", "pull_request_opened", "needs_review", "retryable_error",
            "retry_requested"}
PULL_URL = re.compile(r"https://github\.com/([^/]+/[^/]+)/pull/[1-9][0-9]*")
MAX_STATE_BYTES = 64 * 1024


def job_status(state, repo, ghsa):
    # Match remediate.py's case-insensitive repository key and atomic job.json snapshot.
    identity = hashlib.sha256(f"{repo.casefold()}#{ghsa}".encode()).hexdigest()
    try:
        directory = os.open(state / identity, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open("job.json", os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    raise ValueError("Job status is not a regular file")
                payload = source.read(MAX_STATE_BYTES + 1)
        finally:
            os.close(directory)
    except FileNotFoundError:
        return {"status": "not_started"}

    if len(payload) > MAX_STATE_BYTES:
        raise ValueError("Job status is too large")
    job = json.loads(payload)
    status = job.get("status") if isinstance(job, dict) else None
    if not isinstance(status, str) or status not in STATUSES:
        raise ValueError("Unrecognized job status")

    result = {"status": status}
    step = job.get("step")
    if isinstance(step, str) and step in STEPS.get(status, ()):
        result["step"] = step
    url = job.get("url")
    if status in ("pull_request_opened", "pull_request_merged", "pull_request_closed") and isinstance(url, str):
        match = PULL_URL.fullmatch(url)
        if match and repository(match[1]):
            result["url"] = url
    return result


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        # Request paths may carry private repository and advisory identifiers.
        pass

    def respond(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        self.respond(code, "text/plain", self.responses[code][0].encode())

    def send_status(self, query):
        try:
            fields = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
            repo, = fields["repo"]
            ghsa, = fields["ghsa"]
            if len(repo) > 200 or not repository(repo) or not GHSA.fullmatch(ghsa):
                raise ValueError("Invalid identity")
        except (KeyError, ValueError):
            status, data = 400, {"error": "invalid_identity"}
        else:
            try:
                status, data = 200, job_status(self.server.state, repo, ghsa)
            except (OSError, ValueError, RecursionError):
                status, data = 503, {"error": "status_unavailable"}
        self.respond(status, "application/json", json.dumps(data).encode())

    def do_GET(self):
        host, port = self.server.server_address
        requested_host = self.headers.get_all("Host")
        if requested_host != [f"{host}:{port}"] and not (port == 80 and requested_host == [host]):
            self.send_error(403)
            return
        path, _, query = self.path.partition("?")
        if path == "/api/job":
            self.send_status(query)
            return
        asset = self.server.assets.get(path)
        if asset is None:
            self.send_error(404)
            return
        self.respond(200, *asset)

    do_HEAD = do_GET


def main():
    from service_ready import notify_listening

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path("state"), help="state directory used by remediate.py")
    parser.add_argument("--port", type=int, default=8765, help="loopback HTTP port (default: 8765)")
    parser.add_argument("--brand", default="Remediation desk", help="name displayed in the dashboard header")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    brand = args.brand.strip()
    if not brand or len(brand) > 80 or not brand.isprintable():
        parser.error("--brand must contain 1 to 80 printable characters")
    try:
        assets = {
            route: ("text/html", (ASSETS / name).read_text(encoding="utf-8")
                    .replace("{{brand}}", html.escape(brand)).encode())
            for route, name in PAGES.items()
        }
        assets.update({route: (mime, (ASSETS / name).read_bytes()) for route, (name, mime) in STATIC.items()})
        state = args.state.resolve()
        server = ThreadingHTTPServer(("127.0.0.1", args.port), DashboardHandler)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"Could not start the dashboard: {exc}\n")
    with server:
        server.state = state
        server.assets = assets
        print(f"Dashboard: http://127.0.0.1:{server.server_port}/", flush=True)
        notify_listening(server)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
