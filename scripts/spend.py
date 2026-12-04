#!/usr/bin/env python3
"""Read recorded OpenCode OpenRouter cost estimates without exposing messages."""
from __future__ import annotations

import json
import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote


DEFAULT_DB = Path(__file__).resolve().parent.parent / "state/opencode-v1/data/opencode/opencode.db"


def project_spend(db: Path, workspaces: dict[str, str]) -> dict[str, float] | None:
    """Sum each assistant message once, including child sessions, by workspace.

    None means the database is unavailable or incompatible, not zero spend.
    Only exact workspace directories are attributed; unrelated sessions are ignored.
    """
    try:
        uri = f"file:{quote(str(db.resolve()), safe='/')}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
            rows = conn.execute(
                "SELECT session.directory, message.data FROM message "
                "JOIN session ON message.session_id = session.id"
            )
            totals: dict[str, list[Decimal]] = defaultdict(list)
            for directory, raw in rows:
                if not isinstance(directory, str):
                    continue
                repo = workspaces.get(str(Path(directory).resolve()))
                if repo is None:
                    continue
                try:
                    data = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(data, dict) or data.get("role") != "assistant" or data.get("providerID") != "openrouter":
                    continue
                cost = data.get("cost")
                if isinstance(cost, (float, int)) and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0:
                    totals[repo].append(Decimal(str(cost)))
            return {repo: float(sum(costs)) for repo, costs in totals.items()}
    except (OSError, sqlite3.Error):
        return None


def combined_spend(sources: dict[Path, dict[str, str]]) -> dict[str, float] | None:
    totals = defaultdict(Decimal)
    for db, workspaces in sources.items():
        amounts = project_spend(db, workspaces)
        if amounts is None:
            return None
        for repo, amount in amounts.items():
            totals[repo] += Decimal(str(amount))
    return {repo: float(amount) for repo, amount in totals.items()} if sources else None


def total_project_spend(spend: dict[str, float] | None) -> float | None:
    return None if spend is None else float(sum(Decimal(str(amount)) for amount in spend.values()))
