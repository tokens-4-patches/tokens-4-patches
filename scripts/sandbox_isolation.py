#!/usr/bin/env python3
"""Give every scan target its own Docker Compose project.

A workspace's sandbox scripts call ``docker compose`` with a fixed project
name (``codecome-sandbox`` in most generated sandboxes).  Two targets that run
together would then share one project, so one target's ``down --remove-orphans``
can stop the other's container.  The runner exports a per-target
``COMPOSE_PROJECT_NAME`` before the sandbox is used.

A sandbox that does not exist yet is also given a free host port.  The
bootstrap helper and the phase prompt both use it for the published port and
the application's container port, which keeps existing sandbox scripts working
because they pass ``APP_PORT`` through to the target.  A sandbox that already
exists keeps its own port and scripts; it only gets the isolated project name.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import socket
import tempfile
from pathlib import Path

STATE = "sandbox-isolation.json"
MAX_PROJECT = 63


class IsolationError(ValueError):
    """A fixed, operator-facing reason."""


def project_name(repo: str) -> str:
    """A Docker Compose project name derived from the target slug."""
    name = re.sub(r"[^a-z0-9_-]+", "-", str(repo).lower())
    name = re.sub(r"-+", "-", name).strip("-_")
    if not name or not name[0].isalnum():
        name = "target-" + name
    name = "codecome-" + name
    return name[:MAX_PROJECT].rstrip("-_")


def allocate_port() -> int:
    """Return a currently free TCP port, or the explicit override for tests."""
    override = os.environ.get("T4P_SANDBOX_PORT")
    if override:
        try:
            port = int(override)
        except ValueError:
            raise IsolationError("T4P_SANDBOX_PORT must be an integer") from None
        if not 1 <= port <= 65535:
            raise IsolationError("T4P_SANDBOX_PORT is outside 1..65535")
        return port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("0.0.0.0", 0))
        return int(sock.getsockname()[1])


def _scalar_port(raw: str) -> tuple[int | None, int | None, str] | None:
    """Parse one short-syntax port item: [IP:]HOST:CONTAINER[/PROTOCOL]."""
    token = raw.strip().split("#", 1)[0].strip()
    if not token:
        return None
    token = token.split()[0].strip().strip("\"'")
    protocol = "tcp"
    if "/" in token:
        token, protocol = token.rsplit("/", 1)
        protocol = protocol.lower() or "tcp"
    elif token and token[-1] not in "0123456789":
        return None
    parts = token.split(":")
    try:
        if len(parts) == 1:
            return None, int(parts[0]), protocol
        if len(parts) == 2:
            return (int(parts[0]) if parts[0] else None), int(parts[1]), protocol
        if len(parts) == 3:
            return (int(parts[1]) if parts[1] else None), int(parts[2]), protocol
    except ValueError:
        return None
    return None


def ports(compose_text: str) -> list[dict]:
    """Read the short-syntax port mappings grouped by Compose service."""
    found: list[dict] = []
    services_indent: int | None = None
    service: str | None = None
    in_ports = False
    ports_indent = 0
    in_services = False
    for line in compose_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if stripped == "services:":
            in_services = True
            services_indent = indent
            continue
        if in_services and services_indent is not None and indent <= services_indent and stripped:
            in_services = False
            service = None
        if in_services:
            match = re.match(r"^([A-Za-z0-9_.-]+):\s*(?:#.*)?$", stripped)
            if match and indent == services_indent + 2:
                service = match.group(1)
                in_ports = False
                continue
            if stripped == "ports:":
                in_ports = True
                ports_indent = indent
                continue
            if in_ports:
                if indent <= ports_indent:
                    in_ports = False
                else:
                    item = re.match(r"^-\s+(.+)$", stripped)
                    if not item:
                        continue
                    parsed = _scalar_port(item.group(1))
                    if parsed is not None and service is not None:
                        host, container, protocol = parsed
                        found.append({"service": service, "host": host,
                                      "container": container, "protocol": protocol})
    return found


def _existing_port(entries: list[dict]) -> tuple[int, int]:
    """Return (published host port, container port) for an existing sandbox."""
    for entry in entries:
        if entry["host"]:
            return entry["host"], entry["container"]
    for entry in entries:
        if entry["container"]:
            return entry["container"], entry["container"]
    return 0, 0


def _state_path(work: Path) -> Path:
    return work / STATE


def _read_state(work: Path) -> dict | None:
    try:
        data = json.loads(_state_path(work).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_state(work: Path, state: dict) -> None:
    path = _state_path(work)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False,
                                     encoding="utf-8") as out:
        try:
            json.dump(state, out, indent=2, sort_keys=True)
            out.write("\n")
            out.flush()
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def _update_env(path: Path, project: str, app_port: int | None) -> None:
    """Set the isolated project name, and APP_PORT when this run owns the port."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    output: list[str] = []
    seen_project = False
    seen_port = False
    for line in lines:
        match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        key = match.group(1) if match else None
        if key == "COMPOSE_PROJECT_NAME":
            if not seen_project:
                output.append(f"COMPOSE_PROJECT_NAME={project}")
                seen_project = True
            continue
        if key == "APP_PORT" and app_port is not None:
            if not seen_port:
                output.append(f"APP_PORT={app_port}")
                seen_port = True
            continue
        output.append(line)
    if not seen_project:
        output.append(f"COMPOSE_PROJECT_NAME={project}")
    if app_port is not None and not seen_port:
        output.append(f"APP_PORT={app_port}")
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False,
                                     encoding="utf-8") as out:
        try:
            out.write("\n".join(output).rstrip("\n") + "\n")
            out.flush()
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def prepare(work: Path, repo: str, port: int | None = None,
            new_run: bool = False) -> dict:
    """Isolate the workspace and return the environment assignments."""
    work = Path(work)
    sandbox = work / "sandbox"
    compose = sandbox / "docker-compose.yml"
    text = compose.read_text(encoding="utf-8") if compose.is_file() else ""
    published = ports(text) if text else []
    saved = _read_state(work)
    if not isinstance(saved, dict) or saved.get("repo") != repo:
        saved = None
    state = saved
    if new_run:
        # A sandbox this runner generated owns its port for every later run.
        # Keep exporting APP_PORT when the existing mapping is host==container.
        own_port = bool(saved) and saved.get("mode") == "generated" and compose.is_file() \
            and any(entry["host"] == int(saved.get("port") or 0)
                    and entry["container"] == int(saved.get("port") or 0)
                    for entry in published)
        state = saved if own_port else None

    if state is None:
        if compose.is_file():
            host, _container = _existing_port(published)
            state = {"repo": repo, "project": project_name(repo), "mode": "existing",
                     "port": host, "updated_at": _now()}
        else:
            state = {"repo": repo, "project": project_name(repo), "mode": "generated",
                     "port": port or allocate_port(), "updated_at": _now()}
    else:
        state["project"] = project_name(repo)
        if state.get("mode") == "generated" and compose.is_file():
            wanted = int(state.get("port") or 0)
            if published and not any(entry["host"] == wanted and entry["container"] == wanted
                                     for entry in published):
                # The agent wrote a self-consistent sandbox with a different
                # port. Accept its choice rather than overriding its scripts.
                host, _container = _existing_port(published)
                state["mode"] = "existing"
                state["port"] = host
        state["updated_at"] = _now()
    _write_state(work, state)

    app_port = None
    if state["mode"] == "generated":
        app_port = int(state["port"])
    else:
        # Do not add APP_PORT to a sandbox that never used it. If it does use
        # it, keep it aligned with the host port the sandbox already publishes.
        env_file = sandbox / ".env"
        try:
            if re.search(r"^\s*APP_PORT\s*=", env_file.read_text(encoding="utf-8"), re.M):
                app_port = int(state["port"]) or None
        except OSError:
            pass
    if compose.is_file():
        _update_env(sandbox / ".env", str(state["project"]), app_port)
    port = int(state["port"])
    return {
        "T4P_SANDBOX_MODE": state["mode"],
        "T4P_SANDBOX_PROJECT": state["project"],
        "T4P_SANDBOX_APP_PORT": port,
        "T4P_SANDBOX_LOCK_PORT": port if port > 0 else 0,
    }


def _now() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def shell(values: dict) -> str:
    return " ".join(f"{key}={shlex.quote(str(value))}" for key, value in values.items())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--port", type=int)
    parser.add_argument("--new-run", action="store_true",
                        help="start a new run instead of continuing this workspace")
    parser.add_argument("command", choices=("prepare", "shell"), nargs="?", default="prepare")
    args = parser.parse_args(argv)
    try:
        values = prepare(args.work, args.repo, args.port, args.new_run)
    except IsolationError as exc:
        parser.exit(2, f"sandbox isolation: {exc}\n")
    if args.command == "shell":
        print(shell(values))
    else:
        print(json.dumps(values, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
