#!/usr/bin/env python3
"""Refresh cached GitHub advisory state for submitted findings.

The findings table reads the last known advisory state from ``github_status``.
This worker keeps that cache current so a published or closed advisory stops
looking like a draft. Requests are conditional, honour GitHub's polling and
rate-limit headers, and back off on errors. The review service runs it in the
background; it also works as a standalone command for an operator retry.
"""
from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import sqlite3
import urllib.error
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import github_credential
import github_rate
from remediate import GHSA
from repo_config import normalize

STATES = {"triage", "draft", "published", "closed", "withdrawn"}
POLL_INTERVAL = 600  # Normal minimum interval per advisory.
WAITING_FOR_FORK_INTERVAL = 120
WORKER_INTERVAL = 30  # Check locally for due work; GitHub requests stay slower.
ERROR_INTERVAL = 3600  # Retry authentication/authorization errors hourly.
NOT_FOUND_INTERVAL = 21600  # GitHub may conceal private resources with a 404.
MAX_ERROR_INTERVAL = 86400
MAX_RESPONSE = 1024 * 1024
SYNC_KEY = "__sync__"  # Not a valid repository/finding key.
TABLE = "github_status"


def now() -> datetime:
    return datetime.now(timezone.utc)


def stamp(value: datetime) -> str:
    return value.isoformat()


def after(value: datetime, seconds: int) -> datetime:
    try:
        return value + timedelta(seconds=seconds)
    except OverflowError:
        return datetime.max.replace(tzinfo=timezone.utc)


def parse_time(value) -> datetime | None:
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except (AttributeError, ValueError, OverflowError):
        return None


def header_seconds(headers, name: str) -> int | None:
    try:
        value = int(headers.get(name, ""))
        return value if value >= 0 else None
    except (ValueError, TypeError, AttributeError):
        return None


def retry_at(headers, at: datetime, minimum: int) -> datetime:
    """Honour both retry-after and primary reset when provided, never earlier."""
    minimum = max(minimum, header_seconds(headers, "x-poll-interval") or 0)
    result = after(at, minimum)
    seconds = header_seconds(headers, "retry-after")
    if seconds is not None:
        result = max(result, after(at, seconds))
    else:
        try:
            date = parsedate_to_datetime(headers.get("retry-after", ""))
            if date.tzinfo:
                result = max(result, date.astimezone(timezone.utc))
        except (ValueError, TypeError, AttributeError, OverflowError):
            pass
    if headers and headers.get("x-ratelimit-remaining") == "0":
        reset = header_seconds(headers, "x-ratelimit-reset")
        if reset is not None:
            try:
                result = max(result, datetime.fromtimestamp(reset, timezone.utc))
            except (ValueError, OverflowError, OSError):
                pass
    return result


def poll_interval(record: dict) -> int:
    if record.get("state") == "draft" and record.get("accepted") is True and not record.get("private_fork"):
        return WAITING_FOR_FORK_INTERVAL
    return POLL_INTERVAL


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def private_fork(data: dict) -> dict | None:
    fork = data.get("private_fork")
    if not isinstance(fork, dict) or fork.get("private") is not True:
        return None
    name, repo_id = fork.get("full_name"), fork.get("id")
    if not isinstance(name, str) or type(repo_id) is not int or repo_id <= 0:
        return None
    try:
        if normalize(name) != name:
            return None
    except ValueError:
        return None
    return {"name": name, "id": repo_id}


def _record_rate(headers, state: Path | None) -> None:
    if not headers:
        return
    try:
        github_rate.record(headers, state=state, resource="core")
    except OSError:
        pass


def fetch_advisory(token: str, repo: str, ghsa: str, etag: str | None = None,
                   state: Path | None = None) -> dict:
    # Construct URLs from validated identifiers, never from a ledger URL. Do
    # not forward the token through redirects.
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "tokens-4-patches"}
    if etag:
        headers["If-None-Match"] = etag
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/security-advisories/{ghsa}", headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=15) as response:
            data = json.loads(response.read(MAX_RESPONSE))
            response_headers = dict(response.headers.items())
            _record_rate(response.headers, state)
    except urllib.error.HTTPError as exc:
        _record_rate(exc.headers, state)
        if exc.code != 304 or not etag:
            exc.close()
            raise
        response_headers = dict(exc.headers.items()) if exc.headers else {}
        exc.close()
        return {"not_modified": True, "headers": response_headers}
    if not isinstance(data, dict) or data.get("state") not in STATES or data.get("ghsa_id") != ghsa:
        raise ValueError("Invalid GitHub advisory response")
    submission = data.get("submission")
    return {"state": data["state"],
            "updated_at": data.get("updated_at") if isinstance(data.get("updated_at"), str) else None,
            "accepted": isinstance(submission, dict) and submission.get("accepted") is True,
            "private_fork": private_fork(data), "headers": response_headers}


def read_status(db: Path) -> dict:
    """Read the cached advisory records without creating or writing the database."""
    return _read_table(db, TABLE)


def write_status(db: Path, key: str, value: dict | None) -> None:
    """Store one advisory record, or delete it when ``value`` is None."""
    db = Path(db)
    db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(db, timeout=30)) as conn, conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"CREATE TABLE IF NOT EXISTS {TABLE} "
                     "(finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)")
        if value is None:
            conn.execute(f"DELETE FROM {TABLE} WHERE finding_key=?", (key,))
        else:
            conn.execute(f"INSERT INTO {TABLE} (finding_key, data) VALUES (?, ?) "
                         "ON CONFLICT(finding_key) DO UPDATE SET data=excluded.data",
                         (key, json.dumps(value)))


def sync_once(db: Path, token: str, limit: int = 50) -> bool:
    """Refresh due advisories and report whether a private patch can now start."""
    db = Path(db)
    lock_path = db.parent / "github-sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return _sync_locked(db, token, limit)


def _read_table(db: Path, table: str) -> dict:
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name=? AND type='table'",
                                (table,)).fetchone():
                return {}
            rows = list(conn.execute(f"SELECT finding_key, data FROM {table}"))
    except sqlite3.Error as exc:
        raise ValueError("The findings database is unreadable.") from exc
    records = {}
    for key, raw in rows:
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            records[key] = value
    return records


def _sync_locked(db: Path, token: str, limit: int) -> bool:
    cached = _read_table(db, TABLE)
    submissions = _read_table(db, "submissions")
    current = now()
    global_status = cached.get(SYNC_KEY, {})
    cooldown_until = parse_time(global_status.get("retry_at"))
    if not token:
        active_cooldown = cooldown_until and cooldown_until > current
        missing = {"error": "GitHub token not configured",
                   "retry_at": global_status.get("retry_at") if active_cooldown else None}
        if active_cooldown:
            missing["paused_error"] = global_status.get("paused_error") or global_status.get("error")
        if missing != global_status:
            write_status(db, SYNC_KEY, missing)
        return False
    if cooldown_until and cooldown_until > current:
        if global_status.get("paused_error"):
            write_status(db, SYNC_KEY, {"error": global_status["paused_error"],
                                        "retry_at": global_status["retry_at"]})
        return False
    if global_status:
        write_status(db, SYNC_KEY, None)
    candidates = []
    for key, entry in submissions.items():
        repo, ghsa = entry.get("repo"), entry.get("ghsa_id")
        try:
            valid_repo = isinstance(repo, str) and normalize(repo) == repo
        except ValueError:
            valid_repo = False
        if (entry.get("status") == "submitted" and valid_repo
                and isinstance(entry.get("finding"), str) and key == f"{repo}#{entry['finding']}"
                and isinstance(ghsa, str) and GHSA.fullmatch(ghsa)):
            previous = cached.get(key, {})
            if previous.get("ghsa_id") != ghsa:
                previous = {}
            due = parse_time(previous.get("next_check_at"))
            # Old cache records also get the minimum interval.
            if not due and parse_time(previous.get("checked_at")):
                due = after(parse_time(previous["checked_at"]), POLL_INTERVAL)
            if not due or due <= current:
                candidates.append((key, repo, ghsa, previous))
    candidates.sort(key=lambda item: (item[3].get("checked_at") or "", item[0]))
    fork_ready = False
    for key, repo, ghsa, previous in candidates[:max(0, limit)]:
        current = now()
        record = {"state": previous.get("state"), "updated_at": previous.get("updated_at"),
                  "ghsa_id": ghsa, "checked_at": stamp(current), "etag": previous.get("etag")}
        if "private_fork" in previous:
            record["private_fork"] = previous["private_fork"]
            record["accepted"] = previous.get("accepted", False)
        cooldown = None
        headers = {}
        try:
            # Refresh older cache entries that predate fork discovery.
            etag = (previous.get("etag") if previous.get("state") in STATES
                    and "private_fork" in previous else None)
            result = fetch_advisory(token, repo, ghsa, etag, state=db.parent)
            headers = result.get("headers", {})
            # HTTPMessage provides case-insensitive lookups; normalize dictionaries too.
            headers = {str(name).lower(): value for name, value in headers.items()}
            if not result.get("not_modified"):
                record.update(state=result["state"], updated_at=result.get("updated_at"),
                              etag=headers.get("etag"),
                              private_fork=result.get("private_fork"),
                              accepted=result.get("accepted", False))
            record.update(error=None, failures=0)
            record["next_check_at"] = stamp(retry_at(headers, current, poll_interval(record)))
            if (record["state"] == "draft" and record.get("accepted") is True
                    and record.get("private_fork")
                    and (previous.get("private_fork") != record["private_fork"]
                         or previous.get("accepted") is not True
                         or previous.get("state") != "draft" or previous.get("error"))):
                fork_ready = True
            if headers.get("x-ratelimit-remaining") == "0":
                cooldown = {"error": "GitHub rate limit reached",
                            "retry_at": stamp(retry_at(headers, current, POLL_INTERVAL))}
        except urllib.error.HTTPError as exc:
            headers = {str(name).lower(): value for name, value in (exc.headers.items() if exc.headers else [])}
            failures = (min(previous.get("failures", 0) + 1, 16)
                        if isinstance(previous.get("failures", 0), int) else 1)
            code = exc.code
            limited = (code == 429 or headers.get("x-ratelimit-remaining") == "0"
                       or (code == 403 and "retry-after" in headers))
            message = (f"GitHub rate limit reached (HTTP {code})" if limited
                       else f"GitHub returned HTTP {code}")
            interval = min(MAX_ERROR_INTERVAL, (NOT_FOUND_INTERVAL if code == 404 else
                                                ERROR_INTERVAL if 400 <= code < 500 else POLL_INTERVAL)
                           * (2 ** (failures - 1)))
            until = retry_at(headers, current, interval)
            record.update(error=message, failures=failures, next_check_at=stamp(until))
            # Stop the entire batch on rate limits, auth failures, or server errors.
            if (code in (401, 403, 429) or code >= 500
                    or headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers):
                cooldown = {"error": message, "retry_at": stamp(until)}
            exc.close()
        except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, OverflowError):
            failures = (min(previous.get("failures", 0) + 1, 16)
                        if isinstance(previous.get("failures", 0), int) else 1)
            until = current + timedelta(seconds=min(MAX_ERROR_INTERVAL,
                                                    POLL_INTERVAL * (2 ** (failures - 1))))
            record.update(error="GitHub status unavailable", failures=failures,
                          next_check_at=stamp(until))
            cooldown = {"error": record["error"], "retry_at": stamp(until)}
        write_status(db, key, record)
        if cooldown:
            write_status(db, SYNC_KEY, cooldown)
            break
    return fork_ready


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="findings database")
    parser.add_argument("--limit", type=int, default=50, help="refresh at most this many advisories")
    parser.add_argument("--token", help="GitHub token; defaults to the saved worker token")
    args = parser.parse_args()
    token = args.token or github_credential.worker_token()
    try:
        sync_once(args.db, token, args.limit)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"GitHub advisory sync did not run: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
