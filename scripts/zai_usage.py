#!/usr/bin/env python3
"""Cache Z.AI Coding Plan quota for the private admin dashboard.

The usage page at z.ai is backed by an undocumented monitor endpoint that
accepts the same Personal Coding Plan key as inference::

    GET https://api.z.ai/api/monitor/usage/quota/limit
    Authorization: Bearer <key>

The response has one entry per quota window.  In practice unit 3 is the
5-hour credit window, unit 6 is the weekly window and unit 5 is the monthly
tool-call counter.  The scanner service is the process that holds provider
keys, so it refreshes this snapshot; the review service only reads the cache
and never needs the key.  Neither the key nor the raw provider response is
written to disk or sent to the browser.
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

URL = "https://api.z.ai/api/monitor/usage/quota/limit"
TIMEOUT = 10
MAX_RESPONSE = 256 * 1024
CACHE_NAME = "zai-usage.json"
# The console calls these windows 5-hour, weekly and monthly tool calls.
LIMIT_NAMES = {3: "five_hour", 6: "weekly", 5: "monthly_tools"}
LIMIT_LABELS = {"five_hour": "5-hour quota", "weekly": "Weekly quota",
                "monthly_tools": "Monthly tool calls"}


class UsageError(RuntimeError):
    """A refresh failed.  The message is safe to show: no response bodies."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward a provider key to a redirect destination.
        return None


def state_directory(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    if os.environ.get("T4P_STATE_DIR"):
        return Path(os.environ["T4P_STATE_DIR"])
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "tokens-4-patches"


def cache_path(data_root: Path | None = None) -> Path:
    return state_directory(data_root) / "state" / CACHE_NAME


def _int(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _limit(entry: dict) -> dict | None:
    name = LIMIT_NAMES.get(entry.get("unit"))
    if name is None:
        return None
    used = _int(entry.get("currentValue"))
    total = _int(entry.get("usage"))
    remaining = _int(entry.get("remaining"))
    percentage = _int(entry.get("percentage"))
    if used is not None and total:
        percentage = round(used * 100 / total, 1)
    elif percentage is None:
        return None
    reset = _int(entry.get("nextResetTime"))
    return {"name": name, "label": LIMIT_LABELS[name], "used": used,
            "total": total, "remaining": remaining, "percentage": percentage,
            "reset": reset}


def normalize(payload) -> dict:
    """Reduce a monitor response to the public fields the dashboard needs."""
    if not isinstance(payload, dict):
        raise UsageError("Z.AI returned an unexpected response.")
    if payload.get("success") is False or payload.get("code") not in (None, 200):
        code = _int(payload.get("code"))
        if code in (1001, 401, 403):
            raise UsageError("Z.AI did not accept the Coding Plan API key.")
        raise UsageError("Z.AI could not report this plan's quota." if code is None
                         else f"Z.AI could not report this plan's quota (code {code}).")
    data = payload.get("data")
    limits = data.get("limits") if isinstance(data, dict) else None
    if not isinstance(limits, list):
        raise UsageError("Z.AI returned an unexpected response.")
    windows = {}
    for entry in limits:
        if not isinstance(entry, dict):
            continue
        item = _limit(entry)
        if item is not None:
            windows[item["name"]] = item
    if not windows:
        raise UsageError("This key's plan did not report a quota window.")
    level = data.get("level")
    return {"plan": {"level": level if isinstance(level, str) and 0 < len(level) <= 40 else None},
            "limits": windows}


def _fetch(key: str) -> dict:
    request = urllib.request.Request(URL, headers={
        "Authorization": f"Bearer {key}", "Accept": "application/json",
        "Accept-Language": "en-US,en", "User-Agent": "tokens-4-patches",
    })
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=TIMEOUT) as response:
            raw = response.read(MAX_RESPONSE + 1)
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if code in (401, 403):
            raise UsageError("Z.AI did not accept the Coding Plan API key.") from None
        raise UsageError(f"Z.AI returned HTTP {code}.") from None
    except (OSError, ValueError):
        raise UsageError("Could not reach Z.AI.") from None
    if len(raw) > MAX_RESPONSE:
        raise UsageError("Z.AI's response was too large.")
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        raise UsageError("Z.AI returned an unexpected response.") from None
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
    """Validate a cache file before it reaches the browser."""
    limits = {}
    raw = data.get("limits")
    if isinstance(raw, dict):
        for name in LIMIT_NAMES.values():
            item = raw.get(name)
            if not isinstance(item, dict):
                continue
            limits[name] = {
                "name": name, "label": LIMIT_LABELS[name],
                "used": _int(item.get("used")), "total": _int(item.get("total")),
                "remaining": _int(item.get("remaining")),
                "percentage": (float(item["percentage"])
                               if isinstance(item.get("percentage"), (int, float))
                               and not isinstance(item.get("percentage"), bool) else None),
                "reset": _int(item.get("reset")),
            }
    plan = data.get("plan") if isinstance(data.get("plan"), dict) else {}
    level = plan.get("level") if isinstance(plan.get("level"), str) else None
    source = data.get("source") if data.get("source") in ("live", "unavailable") else "unavailable"
    error = data.get("error") if isinstance(data.get("error"), str) else None
    configured = data.get("configured") if isinstance(data.get("configured"), bool) else None
    updated = data.get("updated_at")
    attempted = data.get("attempted_at")
    return {
        "source": source,
        "plan": {"level": level},
        "limits": limits,
        "updated_at": updated if isinstance(updated, int) and not isinstance(updated, bool) else None,
        "attempted_at": attempted if isinstance(attempted, int) and not isinstance(attempted, bool) else None,
        "configured": configured,
        **({"error": error} if error else {}),
    }


def read_snapshot(data_root: Path | None = None) -> dict:
    """Read the cache the scanner wrote.  Never performs network I/O."""
    data = _read(cache_path(data_root))
    return _public(data) if data else {"source": "unavailable", "plan": {"level": None},
                                       "limits": {}, "updated_at": None,
                                       "attempted_at": None, "configured": None}


def refresh(data_root: Path | None = None, *, key: str | None = None,
            now: float | None = None) -> dict:
    """Fetch the quota and save it, preserving the last good view on failure."""
    path = cache_path(data_root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_name(path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _read(path)
        timestamp = int(time.time() if now is None else now)
        if key is None:
            key = providers.key(providers.PROVIDERS["zai-coding-plan"])
        if not key:
            data.update({"source": data.get("source") or "unavailable",
                         "configured": False, "attempted_at": timestamp,
                         "error": "No Z.AI Coding Plan API key is configured."})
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
        return 0 if snapshot["source"] == "live" else 1
    if snapshot.get("error"):
        print(snapshot["error"])
    for name in ("five_hour", "weekly", "monthly_tools"):
        item = snapshot["limits"].get(name)
        if item:
            used, total = item["used"], item["total"]
            print(f"{item['label']}: {item['percentage']}%" +
                  (f" ({used}/{total})" if used is not None and total else ""))
    # A missing key is a configuration state, not a transient scanner failure.
    if snapshot.get("configured") is False:
        return 0
    return 0 if snapshot["source"] == "live" else 1


if __name__ == "__main__":
    raise SystemExit(main())