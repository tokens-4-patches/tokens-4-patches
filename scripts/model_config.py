#!/usr/bin/env python3
"""Read/write the OpenRouter model slug (config/openrouter.model).

The file stores a bare OpenRouter model id such as
``deepseek/deepseek-v4.1-flash-1017``.  CodeCome expects a provider-qualified
model string, so scripts/lib.sh prefixes ``openrouter/`` when it loads this.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
import urllib.request
from urllib.parse import quote
from pathlib import Path

FILENAME = "openrouter.model"
DEFAULT = "deepseek/deepseek-v4.1-flash-1017"
SLUG_RE = re.compile(r"^[A-Za-z0-9._~:/+@-]+$")


def default_path(config_path: Path) -> Path:
    return Path(config_path).with_name(FILENAME)


def patch_model_path(repo: str | None = None) -> Path:
    root = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'tokens-4-patches/patch-models'
    if repo is None:
        return root / 'default.model'
    return root / 'projects' / (quote(repo.casefold(), safe='') + '.model')


def patch_model(repo: str, explicit: str | None) -> str:
    return normalize(explicit or load(patch_model_path(repo)) or load(patch_model_path())
                     or os.environ.get('OPENROUTER_MODEL') or DEFAULT)


def catalog() -> list[str]:
    """The public OpenRouter catalog requires no API key."""
    with urllib.request.urlopen('https://openrouter.ai/api/v1/models', timeout=8) as response:
        data = response.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise ValueError('Catalog too large')
    entries = json.loads(data)['data']
    if not isinstance(entries, list):
        raise ValueError('Invalid catalog')
    ids = set()
    for entry in entries:
        slug = entry.get('id') if isinstance(entry, dict) else None
        if isinstance(slug, str) and '/' in slug and len(slug) <= 200 and SLUG_RE.fullmatch(slug):
            ids.add(slug)
    return sorted(ids)


def normalize(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    # Accept a pasted full CodeCome model (openrouter/author/model) but store
    # the bare OpenRouter slug.  openrouter/auto (one slash) is a real slug.
    if value.startswith("openrouter/") and value.count("/") >= 2:
        value = value.split("/", 1)[1]
    if any(ch.isspace() for ch in value):
        raise ValueError("model must not contain whitespace")
    if "://" in value or "//" in value:
        raise ValueError("expected an OpenRouter slug like author/model")
    if "/" not in value:
        raise ValueError("expected an OpenRouter slug like author/model")
    if len(value) > 200:
        raise ValueError("model slug is too long")
    if not SLUG_RE.match(value):
        raise ValueError("model slug contains unexpected characters")
    return value


def load(path: Path) -> str:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        try:
            return normalize(line)
        except ValueError:
            return ""
    return ""


def effective(value: str) -> str:
    return f"openrouter/{value or DEFAULT}"


def describe(path: Path) -> dict:
    value = load(path)
    return {
        "model": value or DEFAULT,
        "configured": bool(value),
        "default": DEFAULT,
        "effective": effective(value),
    }


def clear(path: Path) -> bool:
    try:
        Path(path).unlink()
    except FileNotFoundError:
        return False
    return True


def save(path: Path, value: str) -> dict:
    normalized = normalize(value)
    path = Path(path)
    if not normalized:
        clear(path)
        return describe(path)

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(normalized + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return describe(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/openrouter.model")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show", help="effective model")
    sub.add_parser("json", help="normalized status")
    setter = sub.add_parser("set", help="set the bare OpenRouter slug")
    setter.add_argument("model")
    sub.add_parser("reset", help="use the default")
    args = parser.parse_args()

    path = Path(args.config)
    if args.cmd == "show":
        print(describe(path)["effective"])
    elif args.cmd == "json":
        print(json.dumps(describe(path), sort_keys=True))
    elif args.cmd == "set":
        print(json.dumps(save(path, args.model), sort_keys=True))
    elif args.cmd == "reset":
        clear(path)
        print(json.dumps(describe(path), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
