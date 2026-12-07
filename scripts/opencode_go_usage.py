#!/usr/bin/env python3
"""Cache OpenCode Go quota for the private admin dashboard.

The scanner service is the process that holds the provider key, so it refreshes
this snapshot; the review service only reads the cache.  Neither the key nor the
raw provider response is written to disk or sent to the browser.

OpenCode Go reports three shared meters::

    GET https://opencode.ai/inference/go/v1/usage
    Authorization: Bearer <key>

    {"usage": {"rolling": {"status": "ok", "percent": 30,
                           "resetsAt": "2026-11-21T15:00:00.000Z"},
               "weekly": {...}, "monthly": {...}}}
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import providers

URL = "https://opencode.ai/inference/go/v1/usage"
TIMEOUT = 10
MAX_RESPONSE = 256 * 1024
CACHE_NAME = "opencode-go-usage.json"
LIMIT_NAMES = {"rolling": "five_hour", "weekly": "weekly", "monthly": "monthly"}
LIMIT_LABELS = {"five_hour": "5-hour limit", "weekly": "Weekly limit", "monthly": "Monthly limit"}


class UsageError(RuntimeError):
    """A refresh failed.  The message is safe to show: no response bodies."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def state_directory(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    if os.environ.get("T4P_STATE_DIR"):
        return Path(os.environ["T4P_STATE_DIR"])
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "tokens-4-patches"


def cache_path(data_root: Path | None = None) -> Path:
    return state_directory(data_root) / "state" / CACHE_NAME


def _percent(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0, min(100, round(float(value), 1)))


def normalize(payload) -> dict:
    if not isinstance(payload, dict):
        raise UsageError("OpenCode Go returned an unexpected response.")
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        raise UsageError("OpenCode Go returned an unexpected response.")
    limits = {}
    for source, name in LIMIT_NAMES.items():
        item = usage.get(source)
        if not isinstance(item, dict):
            continue
        reset = item.get("resetsAt")
        limits[name] = {
            "name": name,
            "label": LIMIT_LABELS[name],
            "status": item.get("status") if isinstance(item.get("status"), str) else None,
            "percentage": _percent(item.get("percent")),
            "reset": reset if isinstance(reset, str) and 0 < len(reset) <= 40 else None,
        }
    if not limits:
        raise UsageError("This key did not report an OpenCode Go usage window.")
    return {"limits": limits}


def _fetch(key: str) -> dict:
    request = urllib.request.Request(URL, headers={
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
        "User-Agent": "tokens-4-patches",
    })
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=TIMEOUT) as response:
            raw = response.read(MAX_RESPONSE + 1)
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if code in (401, 403):
            raise UsageError("OpenCode Go did not accept the API key or this workspace has no Go subscription.") from None
        raise UsageError(f"OpenCode Go returned HTTP {code}.") from None
    except (OSError, ValueError):
        raise UsageError("Could not reach OpenCode Go.") from None
    if len(raw) > MAX_RESPONSE:
        raise UsageError("OpenCode Go's response was too large.")
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        raise UsageError("OpenCode Go returned an unexpected response.") from None
    return normalize(payload)


def _read(path: Path) -> dict:
    try:
        with path.open("rb") as source:
            data = source.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            return {}
        value = json.loads(data)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, indent=2, sort_keys=True)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _public(data: dict) -> dict:
    limits = {}
    raw = data.get("limits")
    if isinstance(raw, dict):
        for name in LIMIT_NAMES.values():
            item = raw.get(name)
            if not isinstance(item, dict):
                continue
            limits[name] = {
                "name": name,
                "label": LIMIT_LABELS[name],
                "status": item.get("status") if isinstance(item.get("status"), str) else None,
                "percentage": _percent(item.get("percentage")),
                "reset": item.get("reset") if isinstance(item.get("reset"), str) and 0 < len(item["reset"]) <= 40 else None,
            }
    source = data.get("source") if data.get("source") in ("live", "unavailable") else "unavailable"
    error = data.get("error") if isinstance(data.get("error"), str) else None
    configured = data.get("configured") if isinstance(data.get("configured"), bool) else None
    updated = data.get("updated_at")
    attempted = data.get("attempted_at")
    return {
        "source": source,
        "limits": limits,
        "updated_at": updated if isinstance(updated, int) and not isinstance(updated, bool) else None,
        "attempted_at": attempted if isinstance(attempted, int) and not isinstance(attempted, bool) else None,
        "configured": configured,
        **({"error": error} if error else {}),
    }


def read_snapshot(data_root: Path | None = None) -> dict:
    data = _read(cache_path(data_root))
    return _public(data) if data else {"source": "unavailable", "limits": {}, "updated_at": None,
                                       "attempted_at": None, "configured": None}


def refresh(data_root: Path | None = None, *, key: str | None = None,
            now: float | None = None) -> dict:
    path = cache_path(data_root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_name(path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _read(path)
        timestamp = int(time.time() if now is None else now)
        if key is None:
            key = providers.key(providers.PROVIDERS["opencode-go"], data_root)
        if not key:
            data.update({"source": data.get("source") or "unavailable",
                         "configured": False, "attempted_at": timestamp,
                         "error": "No OpenCode Go API key is configured."})
            _write(path, data)
            return _public(data)
        try:
            result = _fetch(key)
        except UsageError as exc:
            data.update({"source": data.get("source") or "unavailable",
                         "configured": True, "attempted_at": timestamp, "error": str(exc)})
            _write(path, data)
            return _public(data)
        data = {"version": 1, "source": "live", "updated_at": timestamp,
                "attempted_at": timestamp, "configured": True, "error": None,
                **result}
        _write(path, data)
        return _public(data)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=None,
                        help="project data root (default: T4P_STATE_DIR or XDG_STATE_HOME)")
    parser.add_argument("--json", action="store_true", help="print the cached snapshot after refreshing")
    args = parser.parse_args()
    snapshot = refresh(args.data_root)
    if args.json:
        print(json.dumps(snapshot, indent=2, sort_keys=True))
    elif snapshot.get("error"):
        print(snapshot["error"])
    for name in ("five_hour", "weekly", "monthly"):
        item = snapshot["limits"].get(name)
        if item and item.get("percentage") is not None:
            print(f"{item['label']}: {item['percentage']:g}%")
    # A missing key is a configuration state, not a transient scanner failure.
    if snapshot.get("configured") is False:
        return 0
    return 0 if snapshot["source"] == "live" else 1


if __name__ == "__main__":
    raise SystemExit(main())
