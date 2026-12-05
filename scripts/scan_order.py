#!/usr/bin/env python3
"""Order scan targets by least recent completion and record each run.

The history lives beside the other private state in ``state/findings.sqlite3``,
so a restart keeps the order without replaying a cycle from the top.
"""
from __future__ import annotations

import argparse
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import repo_config

TABLE = "scan_order"
SCHEMA = (
    f"CREATE TABLE IF NOT EXISTS {TABLE} ("
    "repo TEXT PRIMARY KEY COLLATE NOCASE, "
    "last_finished_at REAL NOT NULL, "
    "last_status INTEGER, "
    "runs INTEGER NOT NULL DEFAULT 0"
    ")"
)


def database(data_root: Path) -> Path:
    return data_root / "state/findings.sqlite3"


def history(path: Path) -> dict[str, float]:
    """Completion timestamps keyed by case-folded repository name."""
    if not path.is_file():
        return {}
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            conn.execute("PRAGMA busy_timeout=5000")
            rows = conn.execute(f"SELECT repo, last_finished_at FROM {TABLE}").fetchall()
    except sqlite3.Error:
        return {}
    values = {}
    for repo, finished in rows:
        if isinstance(repo, str) and isinstance(finished, (int, float)) and finished >= 0:
            values[repo.casefold()] = float(finished)
    return values


def ordered(pool: list[str], completed: dict[str, float]) -> list[str]:
    """Oldest completion first, with configuration order as the tie-breaker."""
    return [
        repo
        for _index, repo in sorted(
            enumerate(pool),
            key=lambda pair: (completed.get(pair[1].casefold(), 0.0), pair[0]),
        )
    ]


def record(data_root: Path, repo: str, status: int | None = None, now: float | None = None) -> str:
    slug = repo_config.normalize(repo)
    path = database(data_root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    finished = time.time() if now is None else now
    if not isinstance(finished, (int, float)) or finished < 0:
        raise ValueError("invalid completion time")
    with closing(sqlite3.connect(path, timeout=10)) as conn, conn:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute(SCHEMA)
        conn.execute(
            f"INSERT INTO {TABLE} (repo, last_finished_at, last_status, runs) "
            "VALUES (?, ?, ?, 1) "
            "ON CONFLICT(repo) DO UPDATE SET "
            "last_finished_at=excluded.last_finished_at, "
            "last_status=excluded.last_status, "
            f"runs={TABLE}.runs + 1",
            (slug, float(finished), status),
        )
    return slug


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    order = commands.add_parser("order", help="print the pool least recently completed first")
    order.add_argument("--config", type=Path, required=True)
    record_command = commands.add_parser("record", help="record that a target run finished")
    record_command.add_argument("--repo", required=True)
    record_command.add_argument("--status", type=int)
    args = parser.parse_args()

    data_root = args.data_root.resolve()
    if args.command == "record":
        try:
            record(data_root, args.repo, args.status)
        except (OSError, sqlite3.Error, ValueError) as exc:
            parser.exit(1, f"could not record the scan result: {exc}\n")
        return 0

    try:
        pool = repo_config.parse(args.config.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        parser.exit(1, f"could not read the target list: {exc}\n")
    for repo in ordered(pool, history(database(data_root))):
        print(repo)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
