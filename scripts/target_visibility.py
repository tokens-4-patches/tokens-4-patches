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
        with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False) as out:
            try:
                json.dump(choices, out, indent=2, sort_keys=True)
                out.write('\n')
                out.flush()
                os.replace(out.name, path)
            finally:
                Path(out.name).unlink(missing_ok=True)
