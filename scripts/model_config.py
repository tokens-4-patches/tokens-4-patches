#!/usr/bin/env python3
"""Read/write saved models.

A saved model is ``provider/model id``, which is exactly the string OpenCode
expects: ``openrouter/deepseek/deepseek-v4.1-flash-1017`` or
``zai-coding-plan/glm-5.4``.  A missing or empty file means the default.

The scanner's default model lives in ``config/model.txt`` next to
``repos.txt``.  Older versions stored a bare OpenRouter slug in
``config/openrouter.model``; that file is read while ``model.txt`` is absent
and removed on the first save, so the two can never disagree.
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import quote

import providers

FILENAME = "model.txt"
LEGACY_FILENAME = "openrouter.model"
DEFAULT_PROVIDER = "openrouter"
DEFAULT_MODEL = f"{DEFAULT_PROVIDER}/deepseek/deepseek-v4.1-flash-1017"


def default_path(config_path: Path) -> Path:
    return Path(config_path).with_name(FILENAME)


def patch_model_path(repo: str | None = None) -> Path:
    root = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'tokens-4-patches/patch-models'
    if repo is None:
        return root / 'default.model'
    return root / 'projects' / (quote(repo.casefold(), safe='') + '.model')


def patch_model(repo: str, explicit: str | None) -> str:
    return normalize(explicit or load(patch_model_path(repo)) or load(patch_model_path())
                     or os.environ.get('OPENROUTER_MODEL') or DEFAULT_MODEL)


def normalize(value: str) -> str:
    """Return ``provider/model``, upgrading bare OpenRouter slugs."""
    value = (value or "").strip()
    if not value:
        return ""
    provider_id, model_id = providers.split(value)
    if providers.valid_model(provider_id, model_id):
        return f"{provider_id}/{model_id}"
    # Anything else is a bare OpenRouter slug, as older versions stored it
    # (``openrouter/auto`` is one such slug, not a provider prefix).
    if providers.valid_model(DEFAULT_PROVIDER, value):
        return f"{DEFAULT_PROVIDER}/{value}"
    raise ValueError("expected provider/model, for example openrouter/author/model or zai-coding-plan/glm-5.4")


def parse(value: str) -> tuple[str, str]:
    """Split a normalized model into ``(provider id, model id)``."""
    return providers.split(normalize(value))


def _first_line(path: Path) -> str | None:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.strip():
            return line
    return ""


def _remove(path: Path) -> bool:
    try:
        Path(path).unlink()
    except OSError:
        return False
    return True


def load(path: Path) -> str:
    """The saved model, or '' when the default applies."""
    for candidate in (path, Path(path).with_name(LEGACY_FILENAME)):
        line = _first_line(candidate)
        if line is None:
            continue
        try:
            return normalize(line)
        except ValueError:
            return ""
    return ""


def effective(value: str) -> str:
    """The model OpenCode should run: the value, or the default."""
    return normalize(value) if (value or "").strip() else DEFAULT_MODEL


def describe(path: Path) -> dict:
    value = load(path)
    model = value or DEFAULT_MODEL
    return {
        "model": model,
        "configured": bool(value),
        "default": DEFAULT_MODEL,
        "provider": providers.provider_of(model),
    }


def clear(path: Path) -> bool:
    removed = _remove(path)
    _remove(Path(path).with_name(LEGACY_FILENAME))
    return removed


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
        _remove(Path(tmp))
        raise
    _remove(path.with_name(LEGACY_FILENAME))
    return describe(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=f"config/{FILENAME}")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show", help="effective model")
    sub.add_parser("json", help="normalized status")
    setter = sub.add_parser("set", help="set provider/model")
    setter.add_argument("model")
    sub.add_parser("reset", help="use the default")
    args = parser.parse_args()

    path = Path(args.config)
    if args.cmd == "show":
        print(describe(path)["model"])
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
