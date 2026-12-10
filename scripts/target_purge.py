#!/usr/bin/env python3
"""Permanently remove a target that is no longer in the configured pool."""
from __future__ import annotations

import fcntl
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from collect_status import read_json
import finding_discussion
import model_config
import relations
import report_stages
from repo_config import normalize, parse
from serve_status import project_activity
import target_visibility

TABLES = ('reviews', 'submissions', 'github_status', 'private_patches')


class PurgeError(ValueError):
    """A fixed, operator-facing reason; nothing was deleted."""


def safe_name(repo: str) -> str:
    return repo.replace('/', '-').replace('.', '-')


def remove(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)


def known_repos(root: Path, config: Path) -> set[str]:
    repos = set(parse(config.read_text())) if config.exists() else set()
    repos.update(target_visibility.load(config))
    overrides = report_stages.document(config.with_name('scan-overrides.json'))
    if isinstance(overrides.get('targets'), dict):
        repos.update(overrides['targets'])
    if (root / 'runs').is_dir():
        repos.update(name for meta in (root / 'runs').glob('*/meta.json')
                     if isinstance(name := read_json(meta).get('repo'), str))
    return repos


def purge(root, db, repo, jobs=None) -> dict:
    try:
        slug = normalize(repo)
    except (AttributeError, ValueError):
        raise PurgeError('Enter owner/name.') from None
    root = Path(root)
    config = root / 'config/repos.txt'
    state = root / 'state'
    db = Path(db) if db is not None else state / 'findings.sqlite3'
    jobs = Path(jobs) if jobs is not None else state
    config.parent.mkdir(parents=True, exist_ok=True)
    with target_visibility.default_path(config).with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pool = parse(config.read_text()) if config.exists() else []
        if any(r.casefold() == slug.casefold() for r in pool):
            raise PurgeError('Remove the target from the pool before deleting it.')
        active, _ = project_activity(root / 'runs', state / 'opencode-v1/data/opencode/opencode.db', state, jobs)
        if any(r.casefold() == slug.casefold() for r in active):
            raise PurgeError('A scan or patch job for this target is still running. Wait for it to finish.')
        safe = safe_name(slug)
        others = {safe_name(r) for r in known_repos(root, config)
                  if isinstance(r, str) and r.casefold() != slug.casefold()}
        if safe in others:
            raise PurgeError('Another target shares this workspace name. Remove its files by hand.')

        records = 0
        prefix = slug.casefold() + '#'
        if db.is_file():
            db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with db.with_name('advisories.lock').open('a') as advisories:
                try:
                    fcntl.flock(advisories, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise PurgeError('A submission is in progress. Try again when it has finished.') from None
                with closing(sqlite3.connect(db)) as conn, conn:
                    conn.execute('PRAGMA trusted_schema=OFF')
                    conn.execute('BEGIN IMMEDIATE')
                    for table in TABLES:
                        if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name=? AND type='table'", (table,)).fetchone():
                            continue
                        keys = [key for key, in conn.execute(f'SELECT finding_key FROM {table}')
                                if isinstance(key, str) and key.casefold().startswith(prefix)]
                        conn.executemany(f'DELETE FROM {table} WHERE finding_key=?', [(key,) for key in keys])
                        records += len(keys)
                    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='scan_order' AND type='table'").fetchone():
                        conn.execute('DELETE FROM scan_order WHERE repo=?', (slug,))

        discussion_db = finding_discussion.database(root)
        if discussion_db.is_file():
            try:
                with closing(sqlite3.connect(discussion_db)) as conn, conn:
                    conn.execute('PRAGMA trusted_schema=OFF')
                    conn.execute('BEGIN IMMEDIATE')
                    keys = [key for key, in conn.execute('SELECT finding_key FROM discussions')
                            if isinstance(key, str) and key.casefold().startswith(prefix)]
                    conn.executemany('DELETE FROM discussions WHERE finding_key=?', [(key,) for key in keys])
            except sqlite3.Error:
                pass

        choices = target_visibility.load(config)
        kept = {name: public for name, public in choices.items() if name.casefold() != slug.casefold()}
        if len(kept) != len(choices):
            target_visibility.atomic_text(target_visibility.default_path(config),
                                          json.dumps(kept, indent=2, sort_keys=True) + '\n')

        overrides_path = config.with_name('scan-overrides.json')
        with overrides_path.with_suffix('.lock').open('a') as overrides_lock:
            fcntl.flock(overrides_lock, fcntl.LOCK_EX)
            overrides = report_stages.document(overrides_path)
            targets = overrides.get('targets')
            changed = False
            if isinstance(targets, dict):
                for name in [name for name in targets if isinstance(name, str) and name.casefold() == slug.casefold()]:
                    del targets[name]
                    changed = True
            if changed:
                target_visibility.atomic_text(overrides_path, json.dumps(overrides, indent=2, sort_keys=True) + '\n')

        model_config.clear(model_config.patch_model_path(slug))
        relations_path = config.with_name('relations.json')
        try:
            if relations_path.exists():
                relations.forget(relations_path, slug)
            relations.remove_inferred(root, slug)
        except (OSError, ValueError):
            pass

        previews = 0
        preview_dir = state / 'advisories'
        prefix = slug.replace('/', '-').casefold() + '--'
        if preview_dir.is_dir():
            for file in preview_dir.iterdir():
                if file.is_symlink() or not file.is_file() or not file.name.casefold().startswith(prefix):
                    continue
                file.unlink(missing_ok=True)
                previews += 1

        patch_jobs = 0
        if jobs.is_dir():
            for job_file in jobs.glob('*/job.json'):
                name = read_json(job_file).get('repo')
                if isinstance(name, str) and name.casefold() == slug.casefold():
                    remove(job_file.parent)
                    patch_jobs += 1
        if (state / 'patch-agents').is_dir():
            for brief in (state / 'patch-agents').glob('*/workspace/brief.json'):
                name = read_json(brief).get('repo')
                if isinstance(name, str) and name.casefold() == slug.casefold():
                    remove(brief.parent.parent)
                    patch_jobs += 1

        workspace = False
        work = root / 'runs' / safe
        name = read_json(work / 'meta.json').get('repo')
        if isinstance(name, str) and name.casefold() == slug.casefold():
            remove(work)
            workspace = True

        clone = root / 'targets' / safe
        clone_present = clone.is_symlink() or clone.exists()
        if clone_present:
            remove(clone)

    return {'records': records, 'previews': previews, 'patch_jobs': patch_jobs,
            'workspace': workspace, 'clone': clone_present}
