"""Admin-only scan progress read from a target workspace's event log."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from collect_status import read_json, runner_lock_held
from repo_config import normalize

PHASES = frozenset(str(phase) for phase in range(1, 7))
STATES = frozenset({'running', 'done', 'failed'})
MAX_EVENTS = 24
TAIL_BYTES = 64 * 1024


def _timestamp(value):
    """Parse an event or metadata timestamp, or return None for unknown values."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _events(path, since):
    """Return the valid events from the end of a workspace log, oldest first."""
    try:
        with path.open('rb') as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - TAIL_BYTES))
            raw = stream.read()
    except OSError:
        return []
    lines = raw.decode('utf-8', errors='replace').splitlines()
    if size > TAIL_BYTES and lines:
        lines = lines[1:]  # The first line may have been cut in half.
    events = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        phase, state = str(event.get('phase', '')), event.get('state')
        # An empty phase marks workspace preparation before phase 1 starts.
        if (phase not in PHASES and phase) or state not in STATES:
            continue
        when = event.get('ts')
        if since is not None:
            moment = _timestamp(when)
            if moment is not None and moment < since:
                continue
        item = {'phase': phase, 'state': state}
        if isinstance(when, str) and when:
            item['ts'] = when
        exit_code = event.get('exit')
        if type(exit_code) is int:
            item['exit'] = exit_code
        events.append(item)
    return events[-MAX_EVENTS:]


def progress(runs_dir):
    """Map pool repos to their current or most recent scan stage.

    Only the private dashboard calls this. The public status response stays a
    strict allowlist and never reads these events.
    """
    found = {}
    if not runs_dir.is_dir():
        return found
    for work in runs_dir.iterdir():
        if not work.is_dir() or work.is_symlink() or work.name.startswith('.'):
            continue
        meta = read_json(work / 'meta.json')
        repo = meta.get('repo')
        try:
            repo = normalize(repo) if isinstance(repo, str) else None
        except ValueError:
            continue
        if not repo:
            continue
        events = _events(work / 'events.jsonl', _timestamp(meta.get('started_at')))
        if not events:
            continue
        running = runner_lock_held(work) is True
        latest = events[-1]
        state = latest['state']
        if state == 'running' and not running:
            state = 'interrupted'
        details = {
            'running': running,
            'phase': latest['phase'],
            'state': state,
            'history': events,
        }
        if latest.get('ts'):
            details['ts'] = latest['ts']
        if isinstance(meta.get('started_at'), str):
            details['started_at'] = meta['started_at']
        previous = found.get(repo)
        if previous is None or (details['running'], details.get('ts', '')) > (previous['running'], previous.get('ts', '')):
            found[repo] = details
    return found
