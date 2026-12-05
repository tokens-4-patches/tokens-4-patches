#!/usr/bin/env python3
"""Queue scans that stopped mid-phase so they continue from that phase.

The scanner loop calls this once on startup. The private dashboard calls the
same helper when an operator resumes an interrupted run by hand.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import repo_config
import run_status
import scan_config
import scan_request
import schedule_config


def interrupted(data_root):
    """Yield (pool repo, phases) for interrupted scans, in pool order."""
    root = Path(data_root)
    config = root / 'config'
    try:
        pool = repo_config.parse((config / 'repos.txt').read_text())
    except OSError:
        return
    if not pool:
        return
    schedule = schedule_config.load(config / 'schedule.json')
    overrides = scan_config.load(config / 'scan-overrides.json')
    progress = run_status.progress(root / 'runs')
    by_name = {name.casefold(): name for name in pool}
    for repo, run in sorted(progress.items()):
        if run.get('state') != 'interrupted':
            continue
        matching = by_name.get(repo.casefold())
        phase = str(run.get('phase', ''))
        if matching is None or (phase and phase not in schedule_config.VALID_PHASES):
            continue
        selected = scan_config.resolve(overrides, matching, schedule['phases'], use_target_phases=True)['phases']
        phases = ([item for item in selected.split() if int(item) >= int(phase)] if phase
                  else selected.split())
        if phases:
            yield matching, ' '.join(phases)


def queue(data_root, repo):
    """Queue one interrupted target; return (pool spelling, phases, added)."""
    try:
        wanted = repo_config.normalize(repo)
    except (AttributeError, ValueError):
        raise scan_request.RequestError('Enter owner/name.') from None
    for matching, phases in interrupted(data_root):
        if matching.casefold() == wanted.casefold():
            added = scan_request.request(Path(data_root) / 'state', Path(data_root) / 'config/repos.txt',
                                         matching, phases, resume=True)
            return matching, phases, added
    raise scan_request.RequestError('No interrupted run was found for this target.')


def queue_all(data_root):
    """Queue every interrupted pool target; return the queued (repo, phases) pairs."""
    queued = []
    for matching, phases in interrupted(data_root):
        if scan_request.request(Path(data_root) / 'state', Path(data_root) / 'config/repos.txt',
                                matching, phases, resume=True):
            queued.append((matching, phases))
    return queued


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-root', type=Path, required=True)
    parser.add_argument('--queue-all', action='store_true', help='queue every interrupted pool target')
    args = parser.parse_args()
    if not args.queue_all:
        parser.error('use --queue-all')
    for repo, phases in queue_all(args.data_root):
        print(f'queued resume for {repo} (phases {phases})')


if __name__ == '__main__':
    main()
