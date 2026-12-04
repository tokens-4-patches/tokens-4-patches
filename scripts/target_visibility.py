#!/usr/bin/env python3
"""Persistent public display choices, independent of the configured scan pool."""
from __future__ import annotations

import json
from pathlib import Path

from repo_config import normalize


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
