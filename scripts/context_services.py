#!/usr/bin/env python3
"""Start and stop opt-in related services for cross-repository validation.

Phases 1-3 only need source context.  A finding that actually crosses a service
boundary needs the other service running for phases 4-5.  An edge can declare a
prebuilt image or a compose file; this helper starts that service on a shared
Docker network, connects the target sandbox to it, and records the reachable URL
for the phase prompt.

Nothing here runs on the host.  Related code only executes inside its own
container, and the helper refuses to publish a service on the host by default
unless the edge explicitly asks for a health check.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import relations


class ServiceError(ValueError):
    """A fixed, operator-facing reason."""


def _safe(value: str, maximum: int = 63) -> str:
    name = re.sub(r"[^a-z0-9-]+", "-", str(value).lower()).strip("-")
    name = re.sub(r"-+", "-", name)
    return (name or "service")[:maximum].rstrip("-")


def service_name(repo: str) -> str:
    return _safe("ctx-" + repo.replace("/", "-"), 63)


def network_name(project: str) -> str:
    return _safe("t4p-ctx-" + project, 63)


def _docker(args, check=False, cwd=None, timeout=180):
    return subprocess.run(["docker", *args], check=check, capture_output=True,
                          text=True, cwd=cwd, timeout=timeout)


def _out(args, cwd=None, check=False):
    result = _docker(args, cwd=cwd)
    if check and result.returncode != 0:
        raise ServiceError((result.stderr or result.stdout or "docker command failed").strip())
    return result.stdout.strip()


def _atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False,
                                     encoding="utf-8") as out:
        try:
            json.dump(value, out, indent=2, sort_keys=True)
            out.write("\n")
            out.flush()
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def services_path(work: Path) -> Path:
    return Path(work) / "context/services.json"


def read_services(work: Path) -> dict:
    try:
        data = json.loads(services_path(work).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_services(work: Path, value: dict) -> None:
    _atomic_json(services_path(work), value)


def host_port(container: str, port: int) -> int:
    text = _out(["port", container, f"{port}/tcp"])
    match = re.search(r":(\d+)\s*$", text)
    if not match:
        raise ServiceError(f"could not discover the published port for {container}")
    return int(match.group(1))


def health(url: str, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return 200 <= response.status < 400
    except (OSError, urllib.error.URLError, ValueError):
        return False


def wait_healthy(url: str, seconds: float = 60.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if health(url):
            return True
        time.sleep(1)
    return False


def _ensure_network(network: str) -> bool:
    """Create the shared network; return True when this call created it."""
    if _docker(["network", "inspect", network]).returncode == 0:
        return False
    _docker(["network", "create", network], check=True)
    return True


def _connect_primary(network: str, project: str) -> None:
    """Attach the sandbox's compose containers to the shared network."""
    if not project:
        return
    ids = _out(["ps", "-q", "--filter", f"label=com.docker.compose.project={project}"]).split()
    for container in ids:
        _docker(["network", "connect", network, container])


def _start_image(item: dict, network: str, timeout: float) -> dict:
    edge = item.get("edge") or {}
    runtime = edge.get("runtime") or {}
    name = service_name(item["repo"])
    port = int(runtime["port"])
    _docker(["rm", "-f", name])
    args = ["run", "-d", "--rm", "--name", name, "--network", network,
            "--label", "t4p.context=1", "--label", f"t4p.context.repo={item['repo']}",
            "--security-opt", "no-new-privileges"]
    for key, value in (runtime.get("env") or {}).items():
        args += ["-e", f"{key}={value}"]
    args += ["-p", f"127.0.0.1::{port}", runtime["image"]]
    result = _docker(args)
    if result.returncode != 0:
        raise ServiceError((result.stderr or result.stdout or "could not start the image").strip())
    published = host_port(name, port)
    url = f"http://{name}:{port}"
    host_url = f"http://127.0.0.1:{published}"
    if runtime.get("health") and not wait_healthy(host_url + runtime["health"], timeout):
        _docker(["rm", "-f", name])
        raise ServiceError(f"{item['repo']} did not become healthy at {host_url}{runtime['health']}")
    return {"repo": item["repo"], "mode": "image", "container": name, "port": port,
            "url": url, "host_url": host_url, "network": network,
            "compose_project": None, "compose_file": None}


def _start_compose(item: dict, network: str, work: Path, timeout: float) -> dict:
    edge = item.get("edge") or {}
    runtime = edge.get("runtime") or {}
    file = (Path(work) / "context" / item["repo"] / runtime["file"]).resolve()
    root = (Path(work) / "context" / item["repo"]).resolve()
    if root not in file.parents:
        raise ServiceError("runtime.file escapes the related repository")
    if not file.is_file():
        raise ServiceError(f"compose file not found: {runtime['file']}")
    project = _safe("t4p-ctx-" + item["repo"].replace("/", "-"))
    service = runtime["service"]
    up = ["compose", "-p", project, "-f", str(file), "up", "-d"]
    if not runtime.get("build"):
        up.append("--no-build")
    up.append(service)
    result = _docker(up, cwd=file.parent)
    if result.returncode != 0:
        raise ServiceError((result.stderr or result.stdout or "could not start compose service").strip())
    container = _out(["compose", "-p", project, "-f", str(file), "ps", "-q", service], cwd=file.parent)
    if not container:
        raise ServiceError(f"compose service {service} did not start")
    _docker(["network", "connect", network, container])
    name = _out(["inspect", "--format", "{{.Name}}", container]).lstrip("/")
    port = int(runtime["port"])
    url = f"http://{name}:{port}"
    published = _out(["compose", "-p", project, "-f", str(file), "port", service, str(port)],
                     cwd=file.parent)
    host_url = None
    match = re.search(r":(\d+)\s*$", published)
    if match:
        host_url = f"http://127.0.0.1:{match.group(1)}"
    if runtime.get("health") and host_url and not wait_healthy(host_url + runtime["health"], timeout):
        raise ServiceError(f"{item['repo']} did not become healthy at {host_url}{runtime['health']}")
    return {"repo": item["repo"], "mode": "compose", "container": name, "port": port,
            "url": url, "host_url": host_url, "network": network,
            "compose_project": project, "compose_file": str(file)}


def start(work: Path, project: str, repo: str, timeout: float = 60.0) -> dict:
    work = Path(work)
    index = relations.read_index(work)
    if not index:
        raise ServiceError("run the target once before starting related services")
    runtimes = [item for item in index.get("repos") or []
                if (item.get("edge") or {}).get("runtime")]
    if not runtimes:
        return {"network": None, "created_network": False,
                "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "services": [], "failures": []}
    # A killed previous run can leave a labelled container behind. These are
    # per-target, and the workspace lock means no other run owns them now.
    stale = _out(["ps", "-q", "--filter", "label=t4p.context=1",
                  "--filter", f"label=t4p.context.repo={repo}"]).split()
    for container in stale:
        _docker(["rm", "-f", container])
    network = network_name(project or repo)
    created = _ensure_network(network)
    _connect_primary(network, project)
    services, failures = [], []
    for item in runtimes:
        edge = item.get("edge") or {}
        try:
            if edge["runtime"].get("mode") == "compose":
                service = _start_compose(item, network, work, timeout)
            else:
                service = _start_image(item, network, timeout)
            services.append(service)
        except (ServiceError, OSError, subprocess.SubprocessError) as exc:
            failures.append({"repo": item["repo"], "error": str(exc)[:500]})
    payload = {"network": network, "created_network": created,
               "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "services": services, "failures": failures}
    write_services(work, payload)
    _refresh_note(work, index, services)
    return payload


def stop(work: Path, project: str = "") -> dict:
    work = Path(work)
    current = read_services(work)
    stopped = []
    for service in current.get("services") or []:
        if service.get("mode") == "compose":
            if service.get("compose_file"):
                _docker(["compose", "-p", service.get("compose_project") or "",
                         "-f", service["compose_file"], "down", "--remove-orphans"])
        elif service.get("container"):
            _docker(["rm", "-f", service["container"]])
        stopped.append(service.get("repo"))
    network = current.get("network")
    if network and current.get("created_network"):
        _docker(["network", "rm", network])
    try:
        services_path(work).unlink()
    except OSError:
        pass
    index = relations.read_index(work)
    if index:
        for item in index.get("repos") or []:
            item.pop("runtime_url", None)
            item.pop("runtime_host_url", None)
        relations.write_note(work, index)
    return {"stopped": [repo for repo in stopped if repo]}


def _refresh_note(work: Path, index: dict, services: list[dict]) -> None:
    values = {service["repo"]: service for service in services}
    for item in index.get("repos") or []:
        service = values.get(item["repo"])
        if service:
            item["runtime_url"] = service.get("url")
            if service.get("host_url") and service["host_url"] != service.get("url"):
                item["runtime_host_url"] = service["host_url"]
    relations.write_note(work, index)


def _print(value) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("start", "stop"):
        command = sub.add_parser(name)
        command.add_argument("--work", type=Path, required=True)
        command.add_argument("--repo", required=True)
        command.add_argument("--project", default="")
        if name == "start":
            command.add_argument("--timeout", type=float, default=60.0)
    args = parser.parse_args(argv)
    try:
        if args.command == "start":
            _print(start(args.work, args.project, args.repo, args.timeout))
        else:
            _print(stop(args.work, args.project))
    except ServiceError as exc:
        parser.exit(2, f"context services: {exc}\n")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"context services: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
