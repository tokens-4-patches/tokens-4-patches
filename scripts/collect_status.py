"""Read the workspace metadata and runner locks used by public status."""
from __future__ import annotations

import fcntl
import json
from pathlib import Path
from typing import Any


def runner_lock_held(work: Path, name: str = ".lock") -> bool | None:
    """Return whether the workspace runner holds its lock, or None if unknown."""
    try:
        with (work / name).open("r") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(lock, fcntl.LOCK_UN)
            return False
    except OSError:
        return None


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}
