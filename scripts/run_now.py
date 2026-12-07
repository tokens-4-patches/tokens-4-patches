#!/usr/bin/env python3
"""Start one target immediately as a transient systemd user service.

Dashboard Run now used to write a marker for the scanner loop, so it waited
for the current run or cycle to finish. The scanner already supports parallel
targets; this module starts the same runner as ``t4p run`` without waiting for
the scheduler loop. Per-target workspace locks and per-port sandbox locks keep
the new run from colliding with an active one.
"""
from __future__ import annotations

import os
import re
import secrets
import subprocess
from pathlib import Path

from collect_status import runner_lock_held
from repo_config import normalize, parse


class StartError(ValueError):
    """A fixed, operator-facing reason with an HTTP status."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _safe_name(repo: str) -> str:
    # Must match safe_name() in scan_lib.sh so the workspace lock is found.
    return repo.replace("/", "-").replace(".", "-")


def _unit_part(repo: str) -> str:
    value = re.sub(r"[^a-z0-9-]+", "-", repo.lower().replace("/", "-")).strip("-")
    return value[:40].strip("-") or "target"


def _environment(data_root: Path) -> dict[str, str]:
    values = {
        "T4P_DATA_ROOT": str(data_root),
        # The dashboard has always used the target's saved phases. t4p run
        # normally treats its phases argument as explicit, so ask it to let the
        # target selection win.
        "T4P_USE_TARGET_PHASES": "1",
    }
    for name in ("T4P_STATE_DIR", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "HOME"):
        value = os.environ.get(name)
        if value:
            values[name] = value
    return values


def start(data_root: Path, config: Path, repo: str, *, t4p: Path | None = None,
          runner=subprocess.run, token: str | None = None) -> dict:
    """Start a scan now; return the pool spelling and transient unit name."""
    data_root = Path(data_root)
    config = Path(config)
    try:
        slug = normalize(repo)
    except (AttributeError, ValueError):
        raise StartError("Enter owner/name.") from None
    try:
        pool = parse(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        raise StartError("The target list could not be read.", 503) from None
    matching = next((name for name in pool if name.casefold() == slug.casefold()), None)
    if matching is None:
        raise StartError("Select a target in the project pool.")
    work = data_root / "runs" / _safe_name(matching)
    if runner_lock_held(work) is True:
        raise StartError("That target is already running.")

    launcher = Path(t4p) if t4p is not None else Path(__file__).resolve().parents[1] / "t4p"
    if not launcher.is_file():
        raise StartError("The runner launcher is missing.", 503)
    unit = f"tokens-4-patches-run-{_unit_part(matching)}-{token or secrets.token_hex(3)}"
    command = [
        "systemd-run", "--user", "--collect", "--quiet",
        f"--unit={unit}",
        f"--description=Scan {matching}",
    ]
    for name, value in _environment(data_root).items():
        command.append(f"--setenv={name}={value}")
    command.extend([str(launcher), "run", matching])
    try:
        result = runner(command, capture_output=True, text=True, timeout=20)
    except FileNotFoundError:
        raise StartError("systemd-run is not available on this host.", 503) from None
    except subprocess.TimeoutExpired:
        raise StartError("The run could not be started in time.", 503) from None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"exit {result.returncode}"
        raise StartError(f"Could not start the run: {reason}", 503)
    return {"repo": matching, "unit": unit}
