#!/usr/bin/env python3
"""Serve the status page and a regenerated /status.json.

The public API exposes the project pool, active runners, and estimated spend.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from collect_status import read_json, runner_lock_held
from repo_config import normalize, parse
import providers
import scan_order
from snapshot_cache import SnapshotCache
from spend import DEFAULT_DB, combined_spend, total_project_spend, usage_history
import target_visibility

WEB_ROOT = Path(__file__).resolve().parent.parent / "web"
DEFAULT_CONFIG = WEB_ROOT.parent / "config/repos.txt"

# Small explicit map: avoids platform mimetypes DB differences entirely.
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}


def public_cycle(state: Path, ordered_pool: list[str] | None) -> dict:
    """Expose only live scheduler state, the next cycle time and public repo names."""
    unavailable = {"status": "unavailable", "next_run": None, "queue": None}
    try:
        with (state / "loop.lock").open("r") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                fcntl.flock(lock, fcntl.LOCK_UN)
                return {"status": "offline", "next_run": None, "queue": None}
        info = read_json(state / "loop.json")
        if not isinstance(info, dict):
            return unavailable
        status = info.get("status")
        if info.get("enabled") is False or status == "disabled":
            return {"status": "disabled", "next_run": None, "queue": None}
        if info.get("enabled") is not True:
            return unavailable
        if status == "running":
            try:
                queue = json.loads((state / "cycle-queue.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                queue = None
            if not isinstance(queue, list) or ordered_pool is None:
                queue = None
            else:
                allowed = set(ordered_pool)
                queue = [repo for repo in queue if isinstance(repo, str) and repo in allowed]
            return {"status": "running", "next_run": None, "queue": queue}
        if status not in ("waiting", "done"):
            return unavailable
        next_run = info.get("next_run")
        if isinstance(next_run, bool) or not isinstance(next_run, int) or next_run <= 0:
            return unavailable
        return {"status": "waiting", "next_run": next_run, "queue": ordered_pool}
    except (OSError, UnicodeError):
        return unavailable


def patch_activity(state: Path, jobs: Path, sources: dict, running: set) -> None:
    # Older installations kept all agent workspaces directly under scheduler state.
    agent_roots = {state / "patch-agents"}
    for job_lock in jobs.glob("*/job.lock"):
        job = job_lock.parent
        agent_roots.add(job / "patch-agents")
        if runner_lock_held(job, "job.lock"):
            repo = read_json(job / "job.json").get("repo")
            if isinstance(repo, str):
                running.add(repo)
    for root in agent_roots:
        for workspace in root.glob("*/workspace"):
            repo = read_json(workspace / "brief.json").get("repo")
            if not isinstance(repo, str):
                continue
            try:
                repo = normalize(repo)
            except ValueError:
                continue
            agent = workspace.parent
            if runner_lock_held(agent, "agent.lock") or runner_lock_held(root.parent, "job.lock"):
                running.add(repo)
            db = agent / "data/opencode/opencode.db"
            if db.is_file():
                sources.setdefault(db.resolve(), {})[str(workspace.resolve())] = repo


def project_sources(runs_dir: Path, db: Path, state: Path, jobs: Path):
    """Return the running repos and the databases that hold their usage."""
    running = set()
    workspaces = {}
    if runs_dir.is_dir():
        for work in runs_dir.iterdir():
            if not work.is_dir() or work.name.startswith("."):
                continue
            repo = read_json(work / "meta.json").get("repo")
            if not isinstance(repo, str):
                # A direct Run now writes its isolation state before the
                # workspace copy finishes, so it is already active without
                # meta.json.
                repo = read_json(work / "sandbox-isolation.json").get("repo")
            if not isinstance(repo, str):
                continue
            try:
                repo = normalize(repo)
            except ValueError:
                continue
            workspaces[str(work.resolve())] = repo
            if runner_lock_held(work) is True:
                running.add(repo)
    sources = {db.resolve(): workspaces} if db.exists() or workspaces else {}
    patch_activity(state, jobs, sources, running)
    return running, sources


def project_activity(runs_dir: Path, db: Path, state: Path, jobs: Path):
    running, sources = project_sources(runs_dir, db, state, jobs)
    return running, combined_spend(sources, providers.billing(state.parent))


def usage_status(runs_dir: Path, db: Path = DEFAULT_DB, state: Path | None = None,
                 jobs: Path | None = None):
    state = state if state is not None else runs_dir.parent / 'state'
    _, sources = project_sources(runs_dir, db, state, jobs if jobs is not None else state)
    return usage_history(sources, providers.billing(state.parent))


def public_status(runs_dir: Path, db: Path = DEFAULT_DB, config: Path = DEFAULT_CONFIG,
                  state: Path | None = None, jobs: Path | None = None) -> dict:
    """Build a strict public allowlist; do not expose private run metadata."""
    try:
        configured = parse(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        configured = None
    try:
        visibility = target_visibility.load(config)
    except (OSError, ValueError, UnicodeError):
        return {"running": [], "pool": None, "spend_usd": None, "total_spend_usd": None,
                "cycle": {"status": "unavailable", "next_run": None, "queue": None}}
    ordered_pool = None if configured is None else [repo for repo in configured if visibility.get(repo, True)]
    state = state if state is not None else runs_dir.parent / "state"
    running, spend = project_activity(runs_dir, db, state, jobs if jobs is not None else state)
    public_repos = set(ordered_pool or [])
    # The scheduler scans least recently completed first, so the waiting order
    # is the same order the next cycle will use.
    cycle_pool = ordered_pool
    if configured is not None and ordered_pool is not None:
        try:
            history = scan_order.history(scan_order.database(state.parent))
            cycle_pool = [repo for repo in scan_order.ordered(configured, history) if repo in public_repos]
        except (OSError, ValueError):
            cycle_pool = ordered_pool
    return {
        "running": sorted(running & public_repos),
        "pool": sorted(public_repos) if ordered_pool is not None else None,
        "cycle": public_cycle(state, cycle_pool),
        "total_spend_usd": total_project_spend(spend),
        "spend_usd": None if spend is None or ordered_pool is None else [
            {"repo": repo, "estimated_usd": amount}
            for repo, amount in sorted(spend.items()) if repo in public_repos
        ],
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "tokens4patches/1"
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, runs_dir: Path, spend_db: Path = DEFAULT_DB,
                 config: Path = DEFAULT_CONFIG, state: Path | None = None, jobs: Path | None = None,
                 status_cache=None, usage_cache=None, **kwargs):
        self.runs_dir = runs_dir
        self.spend_db = spend_db
        self.config = config
        self.state = state
        self.jobs = jobs
        self.status_cache = status_cache
        self.usage_cache = usage_cache
        super().__init__(*args, **kwargs)

    def log_message(self, fmt: str, *args) -> None:  # quieter logs
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)

    def _send(self, code: int, body: bytes, ctype: str, cache: str = "no-store") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        try:
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        path = unquote(urlparse(self.path).path)

        if path in ("/status.json", "/status"):
            def build():
                payload = public_status(self.runs_dir, self.spend_db, self.config, self.state, self.jobs)
                return json.dumps(payload).encode()
            body = self.status_cache.get(build) if self.status_cache is not None else build()
            self._send(200, body, "application/json; charset=utf-8")
            return

        if path == "/usage.json":
            def build():
                payload = usage_status(self.runs_dir, self.spend_db, self.state, self.jobs)
                return json.dumps(payload).encode()
            body = self.usage_cache.get(build) if self.usage_cache is not None else build()
            self._send(200, body, "application/json; charset=utf-8")
            return

        if path == "/healthz":
            self._send(200, b"ok\n", "text/plain; charset=utf-8")
            return

        rel = "index.html" if path in ("", "/", "/ui.html") else path.lstrip("/")
        if rel not in {"index.html", "ui.js", "ui.css", "t4p.png"}:
            self._send(404, b"not found\n", "text/plain; charset=utf-8")
            return
        target = WEB_ROOT / rel
        if target.is_symlink() or not target.is_file():
            self._send(404, b"not found\n", "text/plain; charset=utf-8")
            return

        ctype = CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
        # Bundles have stable URLs; revalidate so redeploys appear immediately.
        self._send(200, target.read_bytes(), ctype, "no-cache")


class StatusServer(ThreadingHTTPServer):
    """Threaded server that treats a client hanging up as ordinary traffic."""

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if isinstance(error, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def main() -> None:
    from service_ready import notify_listening

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", default=os.environ.get("RUNS_DIR", "runs"))
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="configured project pool")
    parser.add_argument("--spend-db", default=str(DEFAULT_DB), help="OpenCode cost database")
    parser.add_argument("--state", default=str(WEB_ROOT.parent / "state"), help="scheduler state directory")
    parser.add_argument("--jobs", type=Path, help="remediation worker state directory (defaults to --state)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    handler = partial(Handler, runs_dir=Path(args.runs).resolve(),
                      config=Path(args.config).resolve(), spend_db=Path(args.spend_db).resolve(),
                      state=Path(args.state).resolve(), jobs=args.jobs,
                      status_cache=SnapshotCache(2.0), usage_cache=SnapshotCache(2.0))
    httpd = StatusServer((args.host, args.port), handler)
    print(f"status page on http://{args.host}:{args.port}/ (runs={args.runs})", flush=True)
    notify_listening(httpd)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
