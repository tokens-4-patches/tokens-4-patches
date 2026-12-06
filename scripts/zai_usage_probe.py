#!/usr/bin/env python3
"""Print the Z.AI Coding Plan quota response for the configured API key.

The usage page is fed by an undocumented monitor API that accepts the same
Coding Plan key as inference:

    GET https://api.z.ai/api/monitor/usage/quota/limit
    Authorization: Bearer <key>

This probe never prints the key. Run it once to confirm what the account
returns, then keep the output for wiring the admin dashboard.

Usage:
    python3 scripts/zai_usage_probe.py
    python3 scripts/zai_usage_probe.py --env-file /path/to/.env
"""
from __future__ import annotations

import argparse
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

BASE = "https://api.z.ai"
MAX_RESPONSE = 256 * 1024
KEY_NAMES = ("ZAI_API_KEY", "ZHIPU_API_KEY", "Z_AI_API_KEY", "GLM_API_KEY")
ENDPOINTS = (
    ("quota", "/api/monitor/usage/quota/limit"),
    ("subscription", "/api/biz/subscription/list"),
)
_ASSIGNMENT = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def env_file() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "tokens-4-patches/.env"


def read_assignments(path: Path) -> dict[str, str]:
    """Read simple KEY=value lines without executing the file."""
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        match = _ASSIGNMENT.match(line.strip())
        if not match:
            continue
        name, raw = match.groups()
        raw = raw.strip()
        if raw[:1] in ("'", '"'):
            quote = raw[0]
            end = raw.find(quote, 1)
            value = raw[1:end] if end != -1 else raw[1:]
        else:
            value = raw.split("#", 1)[0].strip()
        values[name] = value
    return values


def find_key(path: Path | None) -> tuple[str, str]:
    """Return (key, source), preferring the process environment."""
    for name in KEY_NAMES:
        value = os.environ.get(name, "").strip()
        if value:
            return value, f"environment {name}"
    if path and path.is_file():
        values = read_assignments(path)
        for name in KEY_NAMES:
            value = values.get(name, "").strip()
            if value:
                return value, f"{path} {name}"
    return "", ""


def fetch(key: str, path: str) -> tuple[int, dict[str, str], str]:
    request = urllib.request.Request(
        f"{BASE}{path}",
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "Accept-Language": "en-US,en",
            "User-Agent": "tokens-4-patches-usage-probe",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read(MAX_RESPONSE + 1)
            headers = {name: value for name, value in response.headers.items()}
            status = response.status
    except urllib.error.HTTPError as exc:
        body = exc.read(MAX_RESPONSE + 1)
        headers = {name: value for name, value in exc.headers.items()}
        status = exc.code
        exc.close()
    if len(body) > MAX_RESPONSE:
        raise ValueError(f"response from {path} exceeded {MAX_RESPONSE} bytes")
    return status, headers, body.decode("utf-8", "replace")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=env_file(),
                        help="worker env file (default: %(default)s)")
    parser.add_argument("--raw", action="store_true", help="print the response body without pretty-printing")
    args = parser.parse_args()

    key, source = find_key(args.env_file)
    if not key:
        names = ", ".join(KEY_NAMES)
        print(f"No Z.AI key found in the environment or {args.env_file} (looked for {names}).")
        return 2

    print(f"Key:   found in {source} (not shown)")
    print(f"Host:  {BASE}")
    failed = False
    for label, path in ENDPOINTS:
        print(f"\n== {label}: GET {path}")
        try:
            status, headers, text = fetch(key, path)
        except (OSError, ValueError) as exc:
            print(f"request failed: {exc}")
            failed = True
            continue
        print(f"HTTP {status}")
        for name in ("content-type", "x-ratelimit-limit", "x-ratelimit-remaining",
                     "x-ratelimit-reset", "retry-after"):
            if name in headers:
                print(f"{name}: {headers[name]}")
        try:
            body = json.loads(text)
        except ValueError:
            print(text[:4000])
            failed = True
            continue
        if label == "subscription" and not args.raw and isinstance(body, dict) and isinstance(body.get("data"), list):
            # Keep account and order identifiers out of copied probe output.
            fields = ("productName", "productBigTitle", "status", "valid", "autoRenew",
                      "billingCycle", "nextRenewTime", "paymentType")
            body = {**{key: value for key, value in body.items() if key != "data"},
                    "data": [{key: item.get(key) for key in fields}
                             for item in body["data"] if isinstance(item, dict)]}
        print(json.dumps(body, indent=2, ensure_ascii=False) if not args.raw else text)
        if isinstance(body, dict) and not body.get("success", True):
            failed = True
            print(f"\nNote: the API rejected the request: code={body.get('code')} msg={body.get('msg')!r}")
            print("If the message says the user has no coding plan, the key may be a Standard "
                  "key instead of a Personal Coding Plan key.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())