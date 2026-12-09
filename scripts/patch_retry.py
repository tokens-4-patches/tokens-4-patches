#!/usr/bin/env python3
"""Request a manual retry for a patch job that stopped without retrying.

A retryable error is deliberately not retried by the worker: retrying the
same failing step on its own can burn model calls, and the operator may need
to fix the key, token or fork first.  The dashboard calls this module, which
only marks the job; the discovery worker starts it on its next pass.
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from target_visibility import atomic_text

MAX_JOB = 64 * 1024
RETRYABLE = {"retryable_error"}
REQUESTED = "retry_requested"
REQUESTED_STEP = "Waiting for the patch worker to retry."


class RetryError(ValueError):
    """The job cannot be retried, with a message safe for the dashboard."""


def job_directory(state, repo: str, ghsa: str) -> Path:
    identity = hashlib.sha256(f"{repo.casefold()}#{ghsa}".encode()).hexdigest()
    return Path(state) / identity


def request(state, repo, ghsa, *, now: float | None = None) -> dict:
    """Mark one retryable job for the discovery worker, or explain why not."""
    if state is None:
        raise RetryError("Patch job state is unavailable.")
    if not isinstance(repo, str) or not repo or not isinstance(ghsa, str) or not ghsa:
        raise RetryError("Choose a patch job to retry.")
    path = job_directory(state, repo, ghsa) / "job.json"
    try:
        with path.open("rb") as source:
            raw = source.read(MAX_JOB + 1)
        if len(raw) > MAX_JOB:
            raise ValueError
        job = json.loads(raw)
    except (OSError, ValueError, UnicodeError):
        raise RetryError("This patch job is no longer available.") from None
    if not isinstance(job, dict) or job.get("repo") != repo or job.get("ghsa") != ghsa:
        raise RetryError("This patch job is no longer available.")
    status = job.get("status")
    if status == REQUESTED:
        return {"status": REQUESTED}
    if status not in RETRYABLE:
        raise RetryError("This patch job is not waiting for a manual retry.")
    job.update(status=REQUESTED, step=REQUESTED_STEP,
               retry_requested_at=int(time.time() if now is None else now))
    atomic_text(path, json.dumps(job, indent=2) + "\n")
    return {"status": REQUESTED}
