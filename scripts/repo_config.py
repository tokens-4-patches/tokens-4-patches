"""Parse the configured project pool."""
from __future__ import annotations

import argparse
import re
from pathlib import Path

SLUG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*)/[A-Za-z0-9](?:[A-Za-z0-9._-]*)$")


def normalize(raw: str) -> str:
    """Accept owner/name, https://github.com/owner/name(.git), or a trailing slash."""
    value = (raw or "").strip()
    if not value:
        raise ValueError("empty repo")
    value = re.sub(r"^(?:https?://)?(?:www\.)?github\.com/", "", value, flags=re.I)
    value = value.rstrip("/")
    if value.endswith(".git"):
        value = value[:-4]
    if not SLUG_RE.match(value):
        raise ValueError("expected 'owner/name'")
    return value


def parse(text: str) -> list[str]:
    repos: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            repos.append(normalize(stripped))
        except ValueError:
            continue
    return repos


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("command", choices=["list"])
    args = parser.parse_args()
    for repo in parse(args.config.read_text(encoding="utf-8")):
        print(repo)


if __name__ == "__main__":
    main()
