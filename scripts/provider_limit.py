#!/usr/bin/env python3
"""Detect a provider quota/rate-limit error in a CodeCome phase transcript.

The scanner tries the next model in a chain only for this narrow class of
failure.  A prompt or code error must stop the run, because repeating a whole
phase on another model would spend tokens without changing the cause.

CodeCome writes the OpenCode event stream for the last attempt of each phase to
``tmp/last-phase-<phase>-*.jsonl``.  The provider error is a ``session.error``
event; this module reduces that event to a yes/no answer and never prints the
transcript or a key.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

# Substrings that appear in the provider's own limit/entitlement errors.  Keep
# this narrow: a model's reasoning text can contain the word "quota" without
# the request having been rejected.
LIMIT_MARKERS = (
    "usage limit",
    "rate limit",
    "rate-limited",
    "rate limited",
    "too many requests",
    "quota",
    "entitlement",
    "subscription required",
    "insufficient credit",
    "out of credits",
    "credit balance",
    # Provider/model availability failures are retried on the fallback chain.
    "unauthorized",
    "invalid api key",
    "authentication failed",
    "model not found",
    "model unavailable",
    "model is not available",
    "not available for your plan",
    "provider unavailable",
    "provider error",
    "provider failed",
    "provider overloaded",
    "overloaded",
    "service unavailable",
    "internal server error",
    "bad gateway",
    "gateway timeout",
    "connection refused",
    "connection error",
    "network error",
)


def newest_transcript(work: Path, phase: str) -> Path | None:
    pattern = f"last-phase-{phase}-*.jsonl"
    try:
        paths = [path for path in (Path(work) / "tmp").glob(pattern) if path.is_file()]
    except OSError:
        return None
    return max(paths, key=lambda path: path.stat().st_mtime, default=None)


def is_limit(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    for line in lines:
        if '"session.error"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "session.error":
            continue
        error = event.get("properties", {}).get("error")
        if not isinstance(error, dict):
            continue
        data = error.get("data") if isinstance(error.get("data"), dict) else {}
        status = data.get("statusCode", error.get("statusCode"))
        if status in (401, 403, 404, 408, 429, 502, 503, 504):
            return True
        text = json.dumps(error, ensure_ascii=False).lower()
        if any(marker in text for marker in LIMIT_MARKERS):
            return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True, help="target workspace")
    parser.add_argument("--phase", required=True, help="phase id, 1..6")
    args = parser.parse_args()
    return 0 if is_limit(newest_transcript(args.work, args.phase)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
