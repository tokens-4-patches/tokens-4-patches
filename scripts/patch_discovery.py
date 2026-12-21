#!/usr/bin/env python3
"""Start patch jobs for accepted advisories, creating their private fork.

The scanner already keeps the submitted advisory ID on each finding. This
worker reads that saved state, checks active pool targets, and lets GitHub
confirm that the report was accepted. It starts the advisory's temporary
private fork when one is missing, waits for the asynchronous fork, then runs
the same remediate/start path as the CLI, publishing a draft PR by default.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import sqlite3
import time
import urllib.error
from contextlib import closing
from pathlib import Path

import github_credential
import github_rate
import model_config
import patch_agent
import providers
import remediate
import repo_config
from review_records import ledger, saved_findings
from target_visibility import atomic_text

MAX_JOB = 64 * 1024
WAITING_FOR_FORK = remediate.WAITING_FOR_FORK
FORK_CREATING = remediate.FORK_CREATING
CHECK_SECONDS = 300
FORK_POLL_SECONDS = 120
FORK_REQUEST_SECONDS = 10 * 60
CREDIT_SECONDS = 6 * 3600
LOW_WATER = 200


def database(data_root: Path) -> Path:
    return data_root / "state/findings.sqlite3"


def candidates(data_root: Path) -> list[tuple[str, str]]:
    """Submitted advisories for targets that are currently in the scan pool."""
    try:
        pool = {repo.casefold() for repo in repo_config.parse((data_root / "config/repos.txt").read_text(encoding="utf-8"))}
    except (OSError, UnicodeError):
        return []
    submissions = {}
    path = database(data_root)
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
                conn.execute("PRAGMA busy_timeout=5000")
                submissions = ledger(conn, "submissions")
        except (sqlite3.Error, ValueError):
            submissions = {}
    found = {}
    for row in saved_findings(data_root):
        repo, finding = row.get("repo"), row.get("id")
        if not isinstance(repo, str) or not isinstance(finding, str) or repo.casefold() not in pool:
            continue
        if row.get("state") not in ("Confirmed", "Exploited"):
            continue
        entry = submissions.get(f"{repo}#{finding}", {})
        if not isinstance(entry, dict) or entry.get("status") != "submitted":
            continue
        ghsa = entry.get("ghsa_id")
        if isinstance(ghsa, str) and remediate.GHSA.fullmatch(ghsa):
            found[(repo, ghsa)] = True
    return sorted(found)


def job_directory(state: Path, repo: str, ghsa: str) -> Path:
    identity = hashlib.sha256(f"{repo.casefold()}#{ghsa}".encode()).hexdigest()
    return state / identity


def cursor_path(state: Path) -> Path:
    return state / "patch-discovery.json"


def load_cursor(state: Path) -> dict[str, float]:
    try:
        data = json.loads(cursor_path(state).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items()
            if isinstance(key, str) and isinstance(value, (int, float)) and value >= 0}


def save_cursor(state: Path, cursor: dict[str, float]) -> None:
    atomic_text(cursor_path(state), json.dumps(cursor, indent=2, sort_keys=True) + "\n")


def credit_path(state: Path) -> Path:
    return state / "patch-credit.json"


def load_credits(state: Path) -> dict[str, float]:
    try:
        data = json.loads(credit_path(state).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items()
            if isinstance(key, str) and isinstance(value, (int, float)) and value >= 0}


def save_credits(state: Path, credits: dict[str, float]) -> None:
    atomic_text(credit_path(state), json.dumps(credits, indent=2, sort_keys=True) + "\n")


def fork_path(state: Path) -> Path:
    return state / "patch-forks.json"


def load_forks(state: Path) -> dict[str, float]:
    try:
        data = json.loads(fork_path(state).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items()
            if isinstance(key, str) and isinstance(value, (int, float)) and value >= 0}


def save_forks(state: Path, forks: dict[str, float]) -> None:
    atomic_text(fork_path(state), json.dumps(forks, indent=2, sort_keys=True) + "\n")


def saved_job(directory: Path) -> dict:
    try:
        with (directory / "job.json").open("rb") as source:
            data = source.read(MAX_JOB + 1)
        if len(data) > MAX_JOB:
            return {}
        value = json.loads(data)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def should_start(job: dict) -> bool:
    """A new job, a reopened advisory, or an earlier wait for the fork."""
    status = job.get("status")
    if not status:
        return True
    if status in ("advisory_closed", "retry_requested"):
        return True
    return status == "needs_review" and job.get("step") in (WAITING_FOR_FORK, FORK_CREATING)


def prepare(token: str, repo: str, ghsa: str, *, create_fork: bool,
            forks: dict[str, float], now: float) -> tuple[bool, str, bool]:
    """Check an advisory and start its temporary private fork when possible.

    Returns ``(ready, reason, requested)``. ``ready`` means the accepted
    advisory has a separate private fork, ``requested`` means this call asked
    GitHub to create one, and ``reason`` explains a not-ready result.
    """
    try:
        _, fork = remediate.advisory_ready(token, repo, ghsa)
    except patch_agent.NeedsReview as exc:
        return False, str(exc), False
    except urllib.error.HTTPError as exc:
        reason = "rate_limited" if github_rate.limited(exc.headers) else f"GitHub returned HTTP {exc.code}."
        exc.close()
        return False, reason, False
    except (OSError, ValueError):
        return False, "The advisory could not be checked.", False
    if fork is not None:
        # GitHub can list the advisory's fork before the repository itself is
        # ready, so only start once its metadata is visible to the worker.
        try:
            if remediate.verify_fork(token, fork):
                return True, "", False
        except urllib.error.HTTPError as exc:
            reason = "rate_limited" if github_rate.limited(exc.headers) else None
            code = exc.code
            exc.close()
            if reason:
                return False, reason, False
            if code not in (403, 404):
                return False, f"GitHub returned HTTP {code}.", False
        except (OSError, ValueError):
            pass
        return False, FORK_CREATING, False
    if not create_fork:
        return False, WAITING_FOR_FORK, False
    key = f"{repo.casefold()}#{ghsa}"
    # Forking is asynchronous and GitHub may reject a repeated request, so
    # record every attempt before making it and poll the advisory meanwhile.
    if now - forks.get(key, 0) < FORK_REQUEST_SECONDS:
        return False, FORK_CREATING, False
    forks[key] = now
    try:
        remediate.request_fork(token, repo, ghsa)
    except urllib.error.HTTPError as exc:
        reason = ("rate_limited" if github_rate.limited(exc.headers) else
                  f"GitHub returned HTTP {exc.code} while creating the temporary private fork.")
        exc.close()
        return False, reason, True
    except (OSError, ValueError):
        return False, "The temporary private fork could not be created.", True
    return False, FORK_CREATING, True


def run_once(state: Path, data_root: Path, token: str | None = None, dry_run: bool = False,
             limit: int = 1) -> list[dict]:
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be a positive integer")
    state = state.resolve()
    data_root = data_root.resolve()
    config = data_root / "config/repos.txt"
    if not config.is_file():
        raise ValueError(f"target list not found at {config}; check T4P_DATA_ROOT for this service")
    github_rate.configure(state)
    lock_path = state / "patch-discovery.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        now = time.time()
        token = token or github_credential.worker_token()
        if token:
            remaining = (github_rate.snapshot(token, state, max_age=60)
                         .get("resources", {}).get("core", {}).get("remaining"))
            if isinstance(remaining, int) and remaining <= LOW_WATER:
                return [{"status": "deferred", "reason": "github_rate_limit_low",
                         "remaining": remaining}]
        cursor = load_cursor(state)
        credits = load_credits(state)
        forks = load_forks(state)
        changed = credits_changed = forks_changed = False
        results = []
        items = candidates(data_root)
        login = None
        if token and not dry_run and any(
                now - credits.get(f"{repo.casefold()}#{ghsa}", 0) >= CREDIT_SECONDS
                for repo, ghsa in items):
            try:
                login = remediate.bot_login(token)
            except (urllib.error.HTTPError, OSError, ValueError):
                login = None
        started = requested_forks = 0
        try:
            for repo, ghsa in items:
                if started >= limit or requested_forks >= 1:
                    break
                key = f"{repo.casefold()}#{ghsa}"
                # Watching an advisory includes claiming its credit. Keep a
                # slow retry so a rejected permission change is not hammered.
                if token and login and now - credits.get(key, 0) >= CREDIT_SECONDS:
                    try:
                        remediate.claim_credit(token, repo, ghsa, login)
                    except (urllib.error.HTTPError, OSError, ValueError):
                        pass
                    credits[key] = now
                    credits_changed = True
                directory = job_directory(state, repo, ghsa)
                job = saved_job(directory)
                if not should_start(job):
                    continue
                waiting = (job.get("status") == "retry_requested"
                           or (job.get("status") == "needs_review" and job.get("step") in (
                               WAITING_FOR_FORK, FORK_CREATING)))
                # A fork can take a few minutes to become available, so poll
                # faster while a request is recent instead of waiting a full
                # discovery interval.
                interval = (FORK_POLL_SECONDS if key in forks and now - forks[key] < FORK_REQUEST_SECONDS
                            else CHECK_SECONDS)
                if not waiting and now - cursor.get(key, 0) < interval:
                    continue
                if dry_run:
                    if not token:
                        results.append({"repo": repo, "ghsa": ghsa, "status": "would_check"})
                        continue
                    ok, reason, _requested = prepare(
                        token, repo, ghsa, create_fork=False, forks=forks, now=now)
                    results.append({"repo": repo, "ghsa": ghsa,
                                    "status": "would_start" if ok else "waiting",
                                    **({} if ok else {"reason": reason})})
                    if ok:
                        started += 1
                    if reason == "rate_limited":
                        break
                    continue
                if not token:
                    raise RuntimeError("Save a GitHub token in the private dashboard or set GITHUB_TOKEN.")
                ok, reason, requested = prepare(
                    token, repo, ghsa, create_fork=True, forks=forks, now=now)
                if requested:
                    forks_changed = True
                    requested_forks += 1
                cursor[key] = now
                changed = True
                if not ok:
                    status = "creating_fork" if reason == FORK_CREATING else "waiting"
                    results.append({"repo": repo, "ghsa": ghsa, "status": status, "reason": reason})
                    if reason == "rate_limited":
                        break
                    continue
                try:
                    model = model_config.patch_model(repo, None)
                    models = [model] + [item for item in model_config.patch_models(repo, None) if item != model]
                except ValueError as exc:
                    results.append({"repo": repo, "ghsa": ghsa, "status": "model_error", "reason": str(exc)})
                    continue
                available = next((item for item in models
                                  if providers.key(remediate.model_provider(item))), None)
                if available is None:
                    results.append({"repo": repo, "ghsa": ghsa, "status": "missing_key", "model": model})
                    continue
                outcome = remediate.start_job(directory, token, [available] + [item for item in models if item != available],
                                              repo, ghsa, True)
                started += 1
                results.append({"repo": repo, "ghsa": ghsa, "status": "started", "result": outcome["status"]})
            return results
        finally:
            if changed:
                save_cursor(state, cursor)
            if credits_changed:
                save_credits(state, credits)
            if forks_changed:
                save_forks(state, forks)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path("state"), help="patch job state directory")
    parser.add_argument("--data-root", type=Path, required=True, help="deployment data root")
    parser.add_argument("--limit", type=int, default=1, help="start at most this many jobs per run")
    parser.add_argument("--dry-run", action="store_true",
                        help="show jobs that would be started without creating a fork")
    args = parser.parse_args()
    try:
        results = run_once(args.state.resolve(), args.data_root.resolve(), dry_run=args.dry_run,
                           limit=args.limit)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"Automatic patch discovery did not run: {exc}\n")
    print(json.dumps(results, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
