#!/usr/bin/env python3
"""Read and write patch-job messages across advisory and pull-request threads."""
from __future__ import annotations

import hashlib
import re
import sqlite3
import time
import urllib.error
from contextlib import closing
from pathlib import Path

import github_rate

PAGE_SIZE = 100
MAX_PAGES = 5
MESSAGE_DB = "patch-messages.sqlite3"
MESSAGE_TABLE = "patch_messages"
SENDING_TTL = 600
MAX_ATTEMPTS = 5
RETRY_SECONDS = 120
class SurfaceUnavailable(ValueError):
    """The channel exists for readers but GitHub forbids API writes to it."""


SCHEMA = f"""CREATE TABLE IF NOT EXISTS {MESSAGE_TABLE} (
    message_key TEXT PRIMARY KEY,
    job_key TEXT NOT NULL,
    surface TEXT NOT NULL,
    event TEXT NOT NULL,
    body_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    http_status INTEGER,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    sent_at REAL
)"""


def pull_number(job):
    match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/([1-9][0-9]*)", job.get("url", ""))
    fork = job.get("fork")
    if not match or not isinstance(fork, dict) or match.group(1).casefold() != str(fork.get("name", "")).casefold():
        return None
    return int(match.group(2))


def _pages(api, token, path):
    items = []
    separator = "&" if "?" in path else "?"
    for page in range(1, MAX_PAGES + 1):
        batch = api(token, f"{path}{separator}per_page={PAGE_SIZE}&page={page}")
        if not isinstance(batch, list):
            raise ValueError("GitHub returned an invalid comment list.")
        items.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
    return items


def _comment(item, surface, channel):
    if not isinstance(item, dict):
        return None
    number, body = item.get("id"), item.get("body")
    user = item.get("user") if isinstance(item.get("user"), dict) else {}
    author = user.get("login")
    created = item.get("created_at") or item.get("submitted_at")
    updated = item.get("updated_at") or item.get("submitted_at") or created
    if (type(number) is not int or number <= 0 or not isinstance(body, str) or not body.strip()
            or not isinstance(author, str) or not author
            or not isinstance(created, str) or not isinstance(updated, str)):
        return None
    saved = {"id": number, "surface": surface, "channel": channel, "author": author,
             "created_at": created, "updated_at": updated, "body": body}
    for key in ("in_reply_to_id", "pull_request_review_id", "path", "line", "start_line", "side"):
        if key in item and isinstance(item[key], (int, str)):
            saved[key] = item[key]
    if channel == "pr_review_comment":
        saved["reply_to"] = item.get("in_reply_to_id") or number
    return saved


def advisory_comments(token, repo, ghsa, api=None):
    api = api or github_rate.api_json
    path = f"/repos/{repo}/security-advisories/{ghsa}/comments"
    return [saved for item in _pages(api, token, path)
            if (saved := _comment(item, "advisory", "advisory")) is not None]


def _graphql_comments(token, repo, number, api):
    """Read PR conversation comments when the fork has Issues disabled."""
    owner, name = repo.split("/", 1)
    query = (
        "query($owner:String!,$name:String!,$number:Int!){"
        " repository(owner:$owner,name:$name){ pullRequest(number:$number){"
        " comments(first:100){ nodes { databaseId body createdAt updatedAt author { login } } }"
        " } } }"
    )
    data = api(token, "/graphql", {"query": query, "variables": {
        "owner": owner, "name": name, "number": number}})
    nodes = (((data or {}).get("data") or {}).get("repository") or {}).get("pullRequest") or {}
    comments = ((nodes.get("comments") or {}).get("nodes")) if isinstance(nodes, dict) else None
    if not isinstance(comments, list):
        return []
    return [saved for item in comments
            if (saved := _comment({
                "id": item.get("databaseId"), "body": item.get("body"),
                "user": {"login": (item.get("author") or {}).get("login")},
                "created_at": item.get("createdAt"), "updated_at": item.get("updatedAt"),
            }, "pr", "pr")) is not None]


def pull_request_comments(token, job, api=None):
    api = api or github_rate.api_json
    number, fork = pull_number(job), job.get("fork")
    if number is None or not isinstance(fork, dict) or not isinstance(fork.get("name"), str):
        return []
    repo = fork["name"]
    collected = []
    try:
        issue = [saved for item in _pages(api, token, f"/repos/{repo}/issues/{number}/comments")
                 if (saved := _comment(item, "pr", "pr")) is not None]
    except urllib.error.HTTPError as exc:
        # Temporary private forks usually have Issues disabled, which makes the
        # issue-comments endpoint 404 even though the PR conversation exists.
        if exc.code != 404:
            exc.close()
            raise
        exc.close()
        issue = _graphql_comments(token, repo, number, api)
    collected.extend(issue)
    for path, channel in ((f"/repos/{repo}/pulls/{number}/comments", "pr_review_comment"),
                          (f"/repos/{repo}/pulls/{number}/reviews", "pr_review")):
        collected.extend(saved for item in _pages(api, token, path)
                         if (saved := _comment(item, "pr", channel)) is not None)
    return collected


def comments(token, job, api=None):
    api = api or github_rate.api_json
    return (advisory_comments(token, job["repo"], job["ghsa"], api=api)
            + pull_request_comments(token, job, api=api))


def _job_key(job):
    return hashlib.sha256(f"{job['repo'].casefold()}#{job['ghsa']}".encode()).hexdigest()


def _database(state):
    return Path(state) / MESSAGE_DB


def _connect(state, write=False):
    path = _database(state)
    if write:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        created = not path.exists()
        conn = sqlite3.connect(path, timeout=5)
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute(SCHEMA)
        if created:
            path.chmod(0o600)
        return conn
    if not path.is_file():
        return None
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _key(job, surface, event):
    return f"{_job_key(job)}:{surface}:{event}"


def _body_hash(body):
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _mark(state, key, body, surface, event, job_key, status, http_status=None):
    now = time.time()
    with closing(_connect(state, write=True)) as conn, conn:
        if conn.execute(f"SELECT 1 FROM {MESSAGE_TABLE} WHERE message_key=?", (key,)).fetchone():
            conn.execute(
                f"UPDATE {MESSAGE_TABLE} SET status=?, body_hash=?, http_status=?, updated_at=?, "
                "sent_at=CASE WHEN ?='sent' THEN ? ELSE sent_at END WHERE message_key=?",
                (status, _body_hash(body), http_status, now, status, now, key))
        else:
            conn.execute(
                f"INSERT INTO {MESSAGE_TABLE} (message_key, job_key, surface, event, body_hash, status, "
                "attempts, http_status, created_at, updated_at, sent_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (key, job_key, surface, event, _body_hash(body), status, 0 if status == "sent" else 1,
                 http_status, now, now, now if status == "sent" else None))


def _claim(state, key, job, surface, event, body, marker, items):
    """Reserve one message: 'sent', 'wait' or 'send'."""
    now = time.time()
    with closing(_connect(state, write=True)) as conn, conn:
        row = conn.execute(
            f"SELECT status, attempts, updated_at FROM {MESSAGE_TABLE} WHERE message_key=?", (key,)
        ).fetchone()
        if row:
            status, attempts, updated = row
            if status == "sent":
                return "sent"
            if status == "sending" and now - float(updated) < SENDING_TTL:
                return "wait"
            if status == "sending" and items is not None and marker and any(
                    marker in item.get("body", "") for item in items):
                conn.execute(f"UPDATE {MESSAGE_TABLE} SET status='sent', sent_at=?, updated_at=? "
                             "WHERE message_key=?", (now, now, key))
                return "sent"
            if (status == "failed" and attempts >= MAX_ATTEMPTS
                    and now - float(updated) < RETRY_SECONDS * attempts):
                return "wait"
            conn.execute(f"UPDATE {MESSAGE_TABLE} SET status='sending', updated_at=? WHERE message_key=?",
                         (now, key))
            return "send"
        try:
            conn.execute(
                f"INSERT INTO {MESSAGE_TABLE} (message_key, job_key, surface, event, body_hash, status, "
                "attempts, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'sending', 0, ?, ?)",
                (key, _job_key(job), surface, event, _body_hash(body), now, now))
        except sqlite3.IntegrityError:
            return "wait"
        return "send"


def _failed(state, key, job, surface, event, body, code=None):
    _mark(state, key, body, surface, event, _job_key(job), "failed", code)
    with closing(_connect(state, write=True)) as conn, conn:
        conn.execute(f"UPDATE {MESSAGE_TABLE} SET attempts=attempts+1 WHERE message_key=?", (key,))


def _sent(state, key, job, surface, event, body):
    _mark(state, key, body, surface, event, _job_key(job), "sent", 200)


def _post_review_comment(token, repo, number, body, api):
    """Fallback for workspace PRs: a review summary appears in the conversation."""
    try:
        api(token, f"/repos/{repo}/pulls/{number}/reviews", {"body": body, "event": "COMMENT"})
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):
            exc.close()
            raise SurfaceUnavailable("GitHub does not accept comments on this temporary fork pull request.") from None
        raise


def _post_graphql_comment(token, repo, number, body, api):
    pull = api(token, f"/repos/{repo}/pulls/{number}")
    subject = pull.get("node_id") if isinstance(pull, dict) else None
    if not isinstance(subject, str) or not subject:
        raise ValueError("GitHub did not return the pull request node ID.")
    query = ("mutation($subjectId:ID!,$body:String!){"
             " addComment(input:{subjectId:$subjectId,body:$body}){ commentEdge { node { id } } } }")
    data = api(token, "/graphql", {"query": query, "variables": {"subjectId": subject, "body": body}})
    if not isinstance(data, dict):
        raise ValueError("GitHub did not accept the pull request comment.")
    errors = data.get("errors")
    if errors:
        if any("workspace repositories" in str(item.get("message", "")).lower()
               for item in errors if isinstance(item, dict)):
            raise SurfaceUnavailable("GitHub does not accept comments on this temporary fork pull request.")
        raise ValueError("GitHub did not accept the pull request comment.")


def post_comment(token, surface, job, body, api=None, *, state=None, event="comment", marker=None,
                 items=None, reply_to=None):
    api = api or github_rate.api_json
    key = _key(job, surface, event)
    if state is not None and marker and items is not None and any(
            marker in item.get("body", "") for item in items if item.get("surface", "advisory") == surface):
        _sent(state, key, job, surface, event, body)
        return True
    if state is not None:
        decision = _claim(state, key, job, surface, event, body, marker, items)
        if decision == "wait":
            return False
        if decision == "sent":
            return True
    try:
        if surface == "pr":
            number, fork = pull_number(job), job.get("fork")
            if number is None or not isinstance(fork, dict) or not isinstance(fork.get("name"), str):
                return False
            repo = fork["name"]
            posted = False
            if isinstance(reply_to, int) and reply_to > 0:
                try:
                    api(token, f"/repos/{repo}/pulls/{number}/comments",
                        {"body": body, "in_reply_to": reply_to})
                    posted = True
                except urllib.error.HTTPError as exc:
                    if exc.code not in (403, 404):
                        raise
                    exc.close()
            if not posted:
                try:
                    api(token, f"/repos/{repo}/issues/{number}/comments", {"body": body})
                except urllib.error.HTTPError as exc:
                    if exc.code != 404:
                        raise
                    exc.close()
                    try:
                        _post_graphql_comment(token, repo, number, body, api)
                    except (SurfaceUnavailable, ValueError, KeyError, TypeError):
                        _post_review_comment(token, repo, number, body, api)
        else:
            api(token, f"/repos/{job['repo']}/security-advisories/{job['ghsa']}/comments", {"body": body})
    except Exception as exc:
        if state is not None:
            _failed(state, key, job, surface, event, body,
                    getattr(exc, "code", None))
        raise
    if state is not None:
        _sent(state, key, job, surface, event, body)
    return True


def post_status(token, repo, ghsa, event, text, api=None, *, state=None, items=None):
    """Post one idempotent status update to the advisory thread."""
    api = api or github_rate.api_json
    marker = f"<!-- t4p-status:{event} -->"
    if items is None:
        items = advisory_comments(token, repo, ghsa, api=api)
    job = {"repo": repo, "ghsa": ghsa}
    body = f"{text}\n\n{marker}"
    if any(marker in item["body"] for item in items):
        if state is not None:
            _sent(state, _key(job, "advisory", f"status:{event}"), job, "advisory",
                  f"status:{event}", body)
        return True
    if state is not None:
        key = _key(job, "advisory", f"status:{event}")
        decision = _claim(state, key, job, "advisory", f"status:{event}", body, marker, items)
        if decision == "wait":
            return False
        if decision == "sent":
            return True
    try:
        api(token, f"/repos/{repo}/security-advisories/{ghsa}/comments", {"body": body})
    except Exception as exc:
        if state is not None:
            _failed(state, _key(job, "advisory", f"status:{event}"), job, "advisory",
                    f"status:{event}", body, getattr(exc, "code", None))
        raise
    if state is not None:
        _sent(state, _key(job, "advisory", f"status:{event}"), job, "advisory",
              f"status:{event}", body)
    return True
