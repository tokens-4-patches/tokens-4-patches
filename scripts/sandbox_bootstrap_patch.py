#!/usr/bin/env python3
"""Make CodeCome's copied sandbox bootstrap use this run's isolation values.

The runner allocates a host port per target (``T4P_SANDBOX_APP_PORT``) and a
Compose project name (``T4P_SANDBOX_PROJECT``).  A new sandbox must use both
for its published/container port and its project.  The bootstrap helper already
accepts ``--var APP_PORT=...`` and reads ``codecome.yml`` for the project, but
the agent should not have to remember either.  This tiny, idempotent patch adds
the environment values as defaults.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

PORT_MARKER = "T4P_SANDBOX_APP_PORT"
PROJECT_MARKER = "T4P_SANDBOX_PROJECT"
PORT_ANCHOR = "markers = parse_var_args(args.var)"
PROJECT_ANCHOR = "def _docker_compose_project_name() -> str:"
PORT_INJECTION = """{indent}{marker} = os.environ.get({marker!r})
{indent}if {marker}:
{indent}    markers["APP_PORT"] = {marker}
{indent}    markers["PRIMARY_APP_PORT"] = {marker}
"""
PROJECT_INJECTION = """{indent}{marker} = os.environ.get({marker!r})
{indent}if {marker}:
{indent}    return {marker}
"""


def _insert_after(lines: list[str], anchor: str, injection: str, marker: str) -> bool:
    for index, line in enumerate(lines):
        if line.strip() != anchor:
            continue
        indent = line[:len(line) - len(line.lstrip())]
        if anchor.rstrip().endswith(":"):
            indent += "    "
        lines.insert(index + 1, injection.format(indent=indent, marker=marker))
        return True
    return False


def patch(path: Path) -> str:
    """Patch one copied sandbox-bootstrap.py.

    Returns ``patched``, ``unchanged``, ``partial`` (the project helper moved
    upstream) or ``missing``.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return "missing"
    need_port = PORT_MARKER not in text
    need_project = PROJECT_MARKER not in text
    if not need_port and not need_project:
        return "unchanged"
    lines = text.splitlines(keepends=True)
    changed = False
    port_ok = not need_port
    project_ok = not need_project
    if need_port:
        port_ok = _insert_after(lines, PORT_ANCHOR, PORT_INJECTION, PORT_MARKER)
        changed = changed or port_ok
    if need_project:
        project_ok = _insert_after(lines, PROJECT_ANCHOR, PROJECT_INJECTION, PROJECT_MARKER)
        changed = changed or project_ok
    if changed:
        path.write_text("".join(lines), encoding="utf-8")
    if not port_ok:
        return "unpatched"
    return "patched" if project_ok else "partial"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    result = patch(args.path)
    if result in ("unpatched", "partial"):
        print(f"could not fully patch {args.path}: {result}", file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
