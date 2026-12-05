#!/usr/bin/env python3
"""Queue pool targets for the scanner service to run on its next poll."""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote

from collect_status import runner_lock_held
from repo_config import normalize, parse
import schedule_config

DIRECTORY = 'run-now'


class RequestError(ValueError):
    """A fixed, operator-facing reason."""


def pending(state) -> list[str]:
    """Pool spellings of the targets queued for a manual run, sorted. Unreadable markers are skipped."""
    directory = Path(state) / DIRECTORY
    try:
        markers = list(directory.iterdir())
    except OSError:
        return []
    queued = set()
    for marker in markers:
        if marker.is_symlink() or not marker.is_file():
            continue
        try:
            queued.add(normalize(marker.read_text(encoding='utf-8').splitlines()[0]))
        except (OSError, UnicodeError, ValueError, IndexError):
            continue
    return sorted(queued)


def request(state, config, repo, phases=None, resume=False) -> bool:
    """Queue one pool target; True when this call added it, False when it was already queued.

    ``phases`` makes the scanner run that explicit selection instead of the
    target's saved phases. It is used to continue an interrupted run from the
    stage where it stopped.
    """
    try:
        slug = normalize(repo)
    except (AttributeError, ValueError):
        raise RequestError('Enter owner/name.') from None
    selection = None
    if phases is not None:
        try:
            selection = schedule_config.phases(phases, True)
        except ValueError:
            raise RequestError('Select valid scan phases.') from None
    state = Path(state)
    if runner_lock_held(state, 'loop.lock') is not True:
        raise RequestError('The scanner service is not running. Start it with: systemctl --user start tokens-4-patches-scan.service')
    config = Path(config)
    pool = parse(config.read_text()) if config.exists() else []
    matching = next((name for name in pool if name.casefold() == slug.casefold()), None)
    if matching is None:
        raise RequestError('Select a target in the project pool.')
    directory = state / DIRECTORY
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(directory / quote(slug.casefold(), safe=''), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, 'w', encoding='utf-8') as marker:
        marker.write(matching + '\n')
        if selection:
            marker.write(f'phases={selection}\n')
            if resume:
                marker.write('resume=1\n')
    return True
