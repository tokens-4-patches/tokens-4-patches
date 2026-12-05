#!/usr/bin/env python3
"""Track GitHub REST API rate limits from response headers and /rate_limit.

GitHub documents 5,000 core requests per hour for an authenticated user and
30 search requests per minute (60 unauthenticated requests per hour). The
x-ratelimit-* response headers are authoritative, so every call through this
module records them; GET /rate_limit is used for a periodic all-resource
snapshot when the dashboard asks and the cache is stale.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from target_visibility import atomic_text

API = "https://api.github.com"
MAX_RESPONSE = 4 * 1024 * 1024
MAX_CACHE = 512 * 1024
DEFAULT_LIMITS = {"core": 5000, "search": 30, "code_search": 10, "graphql": 5000}
PERIODS = {"core": 3600, "search": 60, "code_search": 60, "graphql": 3600}
DEFAULT_REFRESH_SECONDS = 60
_state: Path | None = None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def configure(state: Path) -> None:
    global _state
    _state = Path(state)


def state_directory(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    if _state is not None:
        return _state
    if os.environ.get("T4P_STATE_DIR"):
        return Path(os.environ["T4P_STATE_DIR"])
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "tokens-4-patches"


def cache_path(explicit: Path | None = None) -> Path:
    return state_directory(explicit) / "github-rate-limit.json"


def _read(path: Path) -> dict:
    try:
        with path.open("rb") as source:
            data = source.read(MAX_CACHE + 1)
        if len(data) > MAX_CACHE:
            return {}
        value = json.loads(data)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def _int(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def limited(headers) -> bool:
    """Whether a response says the primary or secondary limit is exhausted."""
    if headers is None:
        return False
    return _int(headers.get("x-ratelimit-remaining")) == 0 or bool(headers.get("retry-after"))


def _resource_for(path: str) -> str:
    if path.startswith("/search/code"):
        return "code_search"
    if path.startswith("/search"):
        return "search"
    if path.startswith("/graphql"):
        return "graphql"
    return "core"


def _local(data: dict, resource: str, now: float) -> dict:
    local = data.setdefault("local", {})
    entry = local.get(resource)
    period = PERIODS.get(resource, 3600)
    if not isinstance(entry, dict) or not isinstance(entry.get("started"), (int, float)):
        entry = {"started": now, "period": period, "count": 0}
    if now >= entry["started"] + entry["period"]:
        entry = {"started": now, "period": period, "count": 0}
    entry["count"] = int(entry.get("count", 0)) + 1
    local[resource] = entry
    return entry


def record(headers, *, state: Path | None = None, resource: str | None = None,
           now: float | None = None) -> None:
    """Merge one response's rate-limit headers, or count a request locally."""
    path = cache_path(state)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_name(path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _read(path)
        timestamp = time.time() if now is None else now
        data["updated_at"] = timestamp
        resource = (headers.get("x-ratelimit-resource") if headers else None) or resource or "core"
        limit = _int(headers.get("x-ratelimit-limit")) if headers else None
        remaining = _int(headers.get("x-ratelimit-remaining")) if headers else None
        reset = _int(headers.get("x-ratelimit-reset")) if headers else None
        used = _int(headers.get("x-ratelimit-used")) if headers else None
        target = data.setdefault("resources", {}).setdefault(resource, {})
        if limit is not None:
            target["limit"] = limit
        if remaining is not None:
            target["remaining"] = remaining
        if reset is not None:
            target["reset"] = reset
        if used is not None:
            target["used"] = used
        target["source"] = "headers" if limit is not None and remaining is not None else "local"
        target.setdefault("limit", DEFAULT_LIMITS.get(resource, 5000))
        target.setdefault("period_seconds", PERIODS.get(resource, 3600))
        if target["source"] == "local":
            entry = _local(data, resource, timestamp)
            target["used"] = entry["count"]
            target["remaining"] = max(0, target["limit"] - entry["count"])
            target["reset"] = int(entry["started"] + entry["period"])
        _write(path, data)


def _fetch(token: str) -> dict:
    request = urllib.request.Request(
        f"{API}/rate_limit",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "User-Agent": "tokens-4-patches", "X-GitHub-Api-Version": "2022-11-28"},
    )
    with urllib.request.build_opener(NoRedirect).open(request, timeout=10) as response:
        return json.loads(response.read(MAX_RESPONSE))


def _merge_live(data: dict, payload: dict, now: float) -> None:
    resources = payload.get("resources") if isinstance(payload, dict) else None
    if not isinstance(resources, dict):
        return
    target = data.setdefault("resources", {})
    for name, value in resources.items():
        if not isinstance(name, str) or not isinstance(value, dict):
            continue
        limit, remaining = _int(value.get("limit")), _int(value.get("remaining"))
        used, reset = _int(value.get("used")), _int(value.get("reset"))
        if limit is None or remaining is None:
            continue
        target[name] = {"limit": limit, "remaining": remaining,
                        "used": used if used is not None else max(0, limit - remaining),
                        "reset": reset, "source": "live",
                        "period_seconds": PERIODS.get(name, 3600)}
    data["updated_at"] = now


def snapshot(token: str | None = None, state: Path | None = None, *,
             max_age: float = DEFAULT_REFRESH_SECONDS, now: float | None = None,
             refresh: bool = True) -> dict:
    """Return the best current rate-limit view, refreshing from GitHub when due."""
    path = cache_path(state)
    timestamp = time.time() if now is None else now
    data = _read(path)
    updated = data.get("updated_at") if isinstance(data.get("updated_at"), (int, float)) else 0
    known = data.get("resources") if isinstance(data.get("resources"), dict) else {}
    stale = timestamp - updated >= max_age or not {"core", "search"}.issubset(known)
    error = None
    if refresh and token and stale:
        try:
            payload = _fetch(token)
            _merge_live(data, payload, timestamp)
            _write(path, data)
        except urllib.error.HTTPError as exc:
            error = f"GitHub returned HTTP {exc.code}."
            exc.close()
        except (OSError, ValueError):
            error = "GitHub rate limits could not be refreshed."
    resources = data.get("resources") if isinstance(data.get("resources"), dict) else {}
    if not resources:
        local = data.get("local") if isinstance(data.get("local"), dict) else {}
        for name, entry in local.items():
            if not isinstance(entry, dict):
                continue
            limit = DEFAULT_LIMITS.get(name, 5000)
            used = max(0, int(entry.get("count", 0)))
            resources[name] = {"limit": limit, "remaining": max(0, limit - used), "used": used,
                               "reset": int(entry.get("started", timestamp) + entry.get("period", 3600)),
                               "source": "local", "period_seconds": PERIODS.get(name, 3600)}
    return {"source": "live" if any(item.get("source") in ("headers", "live") for item in resources.values())
            else "local" if resources else "unavailable",
            "updated_at": data.get("updated_at"), "resources": resources,
            **({"error": error} if error else {})}


def api_json(token: str, path: str, payload=None, *, state: Path | None = None,
             timeout: float = 20, method: str | None = None):
    """Call the REST API and record the rate-limit headers on success or error."""
    data = None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "User-Agent": "tokens-4-patches", "X-GitHub-Api-Version": "2022-11-28"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    request = urllib.request.Request(f"{API}{path}", data=data, headers=headers,
                                     method=method or ("POST" if data is not None else "GET"))
    resource = _resource_for(path)
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE)
            record(response.headers, state=state, resource=resource)
    except urllib.error.HTTPError as exc:
        record(exc.headers, state=state, resource=resource)
        exc.close()
        raise
    return json.loads(body) if body.strip() else None


def repo_json(token: str, repo: str, endpoint: str, payload=None, *, state: Path | None = None,
              method: str | None = None):
    return api_json(token, f"/repos/{repo}{endpoint}", payload, state=state, method=method)
