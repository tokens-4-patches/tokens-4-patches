#!/usr/bin/env python3
"""Persistent public display choices, independent of the configured scan pool."""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
from pathlib import Path

from repo_config import normalize, parse


def default_path(config: Path) -> Path:
    return config.with_name("target-visibility.json")


def load(config: Path) -> dict[str, bool]:
    path = default_path(config)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("expected an object")
        for repo, public in data.items():
            if not isinstance(repo, str) or normalize(repo) != repo or not isinstance(public, bool):
                raise ValueError("invalid target visibility entry")
        return data
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"Invalid target visibility configuration: {exc}") from exc


def atomic_text(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False) as out:
        try:
            out.write(text)
            out.flush()
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def change_pool(config: Path, raw: str, action: str) -> bool:
    """Add or remove a target, returning True only for a genuinely new target.

    A restored target keeps its earlier settings, so callers can use the return
    value to apply defaults that belong only to a first-time target.
    """
    if not isinstance(raw, str) or action not in ('add', 'remove'):
        raise ValueError('Invalid project change')
    slug = normalize(raw)
    path = default_path(config)
    config.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        text = config.read_text() if config.exists() else ''
        choices = load(config)
        existing = {r.casefold(): r for r in parse(text)}
        known = False
        if action == 'add':
            if slug.casefold() in existing:
                return False
            known = any(r.casefold() == slug.casefold() for r in choices)
            slug = next((r for r in choices if r.casefold() == slug.casefold()), slug)
            choices.setdefault(slug, False)
            text = text + ('\n' if text and not text.endswith('\n') else '') + slug + '\n'
        else:
            if slug.casefold() not in existing:
                return False
            choices.setdefault(existing[slug.casefold()], True)
            text = ''.join(line for line in text.splitlines(keepends=True)
                           if not any(r.casefold() == slug.casefold() for r in parse(line)))
        atomic_text(path, json.dumps(choices, indent=2, sort_keys=True) + '\n')
        atomic_text(config, text)
        return action == 'add' and not known


def set_public(config: Path, repo: str, public: bool) -> None:
    if not isinstance(repo, str) or not isinstance(public, bool):
        raise ValueError('Invalid visibility choice')
    path = default_path(config)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if repo not in parse(config.read_text()):
            raise ValueError('Project is not in the configured pool')
        choices = load(config)
        choices[repo] = public
        atomic_text(path, json.dumps(choices, indent=2, sort_keys=True) + '\n')
