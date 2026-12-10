#!/usr/bin/env python3
"""Cross-repository relations: inference, declared overrides and scan context.

The scanner still audits exactly one repository under ``src/``.  A relation
edge says that another repository is part of the same runtime or supply-chain
story.  Related repositories are checkout out read-only under ``context/`` so
the agent can check reachability, mitigations and ownership without turning a
frontend finding into a backend advisory.
"""
from __future__ import annotations

import argparse
import fcntl
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import repo_config

KINDS = (
    "runtime-backend",
    "auth-proxy",
    "shared-library",
    "contract",
    "deployment",
)
DIRECTIONS = ("outbound", "inbound", "bidirectional")
VALIDATIONS = ("static", "compose")
RUNTIME_MODES = ("image", "compose")
MAX_CONTEXT = 12
MAX_EVIDENCE = 8
MAX_NOTES = 4000
MAX_SURFACES = 32
MAX_INFERRED = 48
TEXT_LIMIT = 512 * 1024
SCAN_LIMIT = 48 * 1024 * 1024
AUTH_NAMES = frozenset({
    "wonderwall", "texas", "tokendings", "azurerator", "digdirator",
    "kafkarator", "token-support", "liberator",
})
SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "vendor", "target", "build",
    "dist", "out", "coverage", ".next", ".nuxt", ".venv", "venv", "env",
    "__pycache__", ".pytest_cache", ".cache", ".pnpm-store", "tmp", "bin",
    "obj", ".gradle", ".idea", ".vscode",
})
# Dot-directories that describe deployment or CI are small and often contain
# the strongest relation evidence (NAIS image and accessPolicy entries).
KEEP_DOT_DIRS = frozenset({".nais", ".github", ".gitlab", ".circleci", ".k8s"})


class RelationError(ValueError):
    """A fixed, operator-facing reason."""


def default_path(config: Path) -> Path:
    return Path(config).with_name("relations.json")


def _text(value, name, maximum=4000):
    if not isinstance(value, str):
        raise RelationError(f"{name} must be a string")
    value = value.strip()
    if not value or len(value) > maximum:
        raise RelationError(f"{name} must be 1 to {maximum} characters")
    return value


def _repo(value, name):
    if not isinstance(value, str):
        raise RelationError(f"{name} must be owner/name")
    try:
        return repo_config.normalize(value)
    except (AttributeError, ValueError):
        raise RelationError(f"{name} must be owner/name") from None


def _string_list(value, name, maximum=MAX_SURFACES):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > maximum:
        raise RelationError(f"{name} must be a list of at most {maximum} strings")
    result = []
    for item in value:
        result.append(_text(item, name, 512))
    return result


def normalize_runtime(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise RelationError("runtime must be an object")
    mode = value.get("mode", "image")
    if mode not in RUNTIME_MODES:
        raise RelationError("runtime.mode must be image or compose")
    port = value.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise RelationError("runtime.port must be an integer from 1 to 65535")
    health = value.get("health")
    if health is not None:
        health = _text(health, "runtime.health", 512)
        if not health.startswith("/"):
            raise RelationError("runtime.health must start with /")
    env = value.get("env", {})
    if not isinstance(env, dict) or len(env) > 32:
        raise RelationError("runtime.env must be an object of at most 32 entries")
    normalized_env = {}
    for key, item in env.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise RelationError("runtime.env keys must be environment variable names")
        normalized_env[key] = _text(item, "runtime.env value", 2048)
    result = {"mode": mode, "port": port, "env": normalized_env}
    if health is not None:
        result["health"] = health
    if mode == "image":
        result["image"] = _text(value.get("image"), "runtime.image", 512)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:@-]*", result["image"]):
            raise RelationError("runtime.image is not a valid image reference")
    else:
        file = _text(value.get("file"), "runtime.file", 512)
        parts = Path(file).parts
        if file.startswith("/") or ".." in parts:
            raise RelationError("runtime.file must be a relative path inside the related repository")
        result["file"] = file
        result["service"] = _text(value.get("service"), "runtime.service", 256)
        build = value.get("build", False)
        if type(build) is not bool:
            raise RelationError("runtime.build must be a boolean")
        result["build"] = build
    return result


def normalize_edge(value):
    if not isinstance(value, dict):
        raise RelationError("each edge must be an object")
    source = _repo(value.get("from"), "edge.from")
    target = _repo(value.get("to"), "edge.to")
    if source == target:
        raise RelationError("edge.from and edge.to must differ")
    kind = value.get("kind", "runtime-backend")
    if kind not in KINDS:
        raise RelationError("edge.kind must be one of " + ", ".join(KINDS))
    direction = value.get("direction", "outbound")
    if direction not in DIRECTIONS:
        raise RelationError("edge.direction must be one of " + ", ".join(DIRECTIONS))
    validation = value.get("validation", "static")
    if validation not in VALIDATIONS:
        raise RelationError("edge.validation must be static or compose")
    notes = value.get("notes")
    if notes is not None:
        notes = _text(notes, "edge.notes", MAX_NOTES)
    return {
        "from": source,
        "to": target,
        "kind": kind,
        "direction": direction,
        "validation": validation,
        "surfaces": _string_list(value.get("surfaces"), "edge.surfaces"),
        **({"notes": notes} if notes else {}),
        **({"runtime": normalize_runtime(value.get("runtime"))}
           if value.get("runtime") is not None else {}),
    }


def _suppression(value):
    if not isinstance(value, dict):
        raise RelationError("each suppression must be an object")
    return {"from": _repo(value.get("from"), "suppress.from"),
            "to": _repo(value.get("to"), "suppress.to")}


def normalize_document(value):
    if not isinstance(value, dict):
        raise RelationError("relations config must be an object")
    aliases = value.get("aliases", {})
    if not isinstance(aliases, dict) or len(aliases) > 256:
        raise RelationError("aliases must be an object of at most 256 entries")
    normalized_aliases = {}
    for key, target in aliases.items():
        normalized_aliases[_text(key, "alias", 512)] = _repo(target, "alias target")
    edges, seen = [], set()
    for raw in value.get("edges", []):
        edge = normalize_edge(raw)
        pair = (edge["from"], edge["to"])
        if pair in seen:
            edges = [item for item in edges if (item["from"], item["to"]) != pair]
        seen.add(pair)
        edges.append(edge)
    suppress, seen = [], set()
    for raw in value.get("suppress", []):
        item = _suppression(raw)
        pair = (item["from"], item["to"])
        if pair not in seen:
            seen.add(pair)
            suppress.append(item)
    return {"aliases": normalized_aliases, "edges": edges, "suppress": suppress}


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False, encoding="utf-8") as out:
        try:
            out.write(text)
            out.flush()
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def load(path: Path) -> dict:
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return normalize_document({})
    try:
        return normalize_document(json.loads(raw))
    except (ValueError, TypeError) as exc:
        raise RelationError(f"invalid relations config: {exc}") from None


def save(path: Path, document: dict) -> None:
    document = normalize_document(document)
    _atomic_text(Path(path), json.dumps(document, indent=2, sort_keys=True) + "\n")


def _locked(path: Path):
    lock = path.with_suffix(path.suffix + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    return lock.open("a")


def save_edge(path: Path, raw_edge) -> dict:
    path = Path(path)
    edge = normalize_edge(raw_edge)
    with _locked(path) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        document = load(path)
        pair = (edge["from"], edge["to"])
        document["edges"] = [item for item in document["edges"]
                             if (item["from"], item["to"]) != pair]
        document["suppress"] = [item for item in document["suppress"]
                                if (item["from"], item["to"]) != pair]
        document["edges"].append(edge)
        save(path, document)
    return edge


def delete_edge(path: Path, source: str, target: str, suppress: bool = True) -> None:
    path = Path(path)
    pair = (_repo(source, "from"), _repo(target, "to"))
    with _locked(path) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        document = load(path)
        document["edges"] = [item for item in document["edges"]
                             if (item["from"], item["to"]) != pair]
        if suppress and pair not in {(item["from"], item["to"]) for item in document["suppress"]}:
            document["suppress"].append({"from": pair[0], "to": pair[1]})
        save(path, document)


def forget(path: Path, repo: str) -> None:
    """Remove every declared and suppressed edge that names a deleted target."""
    path = Path(path)
    repo = _repo(repo, "repo")
    with _locked(path) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        document = load(path)
        document["edges"] = [edge for edge in document["edges"]
                             if repo not in (edge["from"], edge["to"])]
        document["suppress"] = [item for item in document["suppress"]
                                if repo not in (item["from"], item["to"])]
        save(path, document)


def remove_inferred(data_root: Path, repo: str) -> None:
    path = inferred_path(data_root)
    if not path.exists():
        return
    with _locked(path) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict) and data.pop(repo, None) is not None:
            _atomic_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def inferred_path(data_root: Path) -> Path:
    return Path(data_root) / "state" / "relations-inferred.json"


def _inference_metadata(normalized: list[dict], raw: list) -> list[dict]:
    """Keep the evidence that makes an inferred edge reviewable."""
    for edge, original in zip(normalized, raw):
        if not isinstance(original, dict) or original.get("source") != "inferred":
            continue
        edge["source"] = "inferred"
        confidence = original.get("confidence")
        edge["confidence"] = confidence if confidence in ("low", "medium", "high") else "low"
        evidence = original.get("evidence")
        edge["evidence"] = [str(item)[:512] for item in evidence[:MAX_EVIDENCE]] \
            if isinstance(evidence, list) else []
    return normalized


def load_inferred(data_root: Path) -> dict:
    try:
        data = json.loads(inferred_path(data_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    result = {}
    for repo, edges in data.items():
        if not isinstance(repo, str) or not isinstance(edges, list):
            continue
        try:
            pairs = [(normalize_edge(edge), edge) for edge in edges if isinstance(edge, dict)]
            normalized = _inference_metadata([item[0] for item in pairs], [item[1] for item in pairs])
        except RelationError:
            continue
        if normalized:
            result[repo] = normalized
    return result


def save_inferred(data_root: Path, repo: str, edges: list[dict]) -> None:
    path = inferred_path(data_root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _locked(path) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except (OSError, ValueError):
            pass
        normalized = normalize_document({"edges": edges})["edges"]
        data[repo] = _inference_metadata(normalized, edges)
        _atomic_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def _token_map(known: set[str], aliases: dict[str, str]) -> dict[str, str]:
    tokens = {}
    for repo in known:
        for token in (repo, f"github.com/{repo}", f"https://github.com/{repo}",
                      f"ghcr.io/{repo}", f"docker.io/{repo}", f"quay.io/{repo}"):
            tokens[token.casefold()] = repo
    for token, repo in aliases.items():
        tokens[token.casefold()] = repo
    return tokens


def _kind_for(token: str, path: str, repo: str) -> str:
    name = repo.split("/", 1)[-1].casefold()
    if name in AUTH_NAMES:
        return "auth-proxy"
    if token.startswith(("ghcr.io/", "docker.io/", "quay.io/")) or path.startswith((".nais/", "k8s/")):
        return "runtime-backend"
    if path.startswith(("charts/", "helm/", "deploy/")) or Path(path).name in (
            "Chart.yaml", "values.yaml", "kustomization.yaml"):
        return "deployment"
    if Path(path).name in ("package.json", "go.mod", "go.sum", "pom.xml", "build.gradle",
                           "build.gradle.kts", "Cargo.toml", "requirements.txt",
                           "pyproject.toml", "composer.json"):
        return "shared-library"
    return "shared-library"


def _confidence_for(token: str, path: str) -> str:
    if token.startswith(("ghcr.io/", "docker.io/", "quay.io/")):
        return "high"
    if path.startswith((".nais/", "k8s/", "charts/", "helm/", "deploy/")):
        return "high"
    if Path(path).name in ("package.json", "go.mod", "pom.xml", "build.gradle",
                           "build.gradle.kts", "Cargo.toml", "requirements.txt",
                           "pyproject.toml", "composer.json"):
        return "high"
    if token.startswith(("github.com/", "https://github.com/")):
        return "medium"
    return "low"


def _files(root: Path):
    total = 0
    for base, dirs, names in os.walk(root):
        dirs[:] = [name for name in dirs
                   if name not in SKIP_DIRS
                   and (not name.startswith(".") or name in KEEP_DOT_DIRS)]
        for name in names:
            if name.startswith(".") and name not in (".env.example",):
                continue
            path = Path(base) / name
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                size = path.stat().st_size
            except OSError:
                continue
            if size > TEXT_LIMIT:
                continue
            total += size
            if total > SCAN_LIMIT:
                return
            yield path


def infer(snapshot: Path, repo: str, known: set[str], aliases: dict[str, str]) -> list[dict]:
    """Infer outbound edges from references in a source snapshot.

    Only candidate repositories that the operator already knows about (the scan
    pool, declared endpoints or aliases) are accepted.  That keeps the graph
    from auto-cloning arbitrary GitHub projects found in documentation.
    """
    snapshot = Path(snapshot)
    if not snapshot.is_dir():
        return []
    known = {item for item in known if item and item != repo}
    if not known:
        return []
    tokens = _token_map(known, aliases)
    if not tokens:
        return []
    alternatives = "|".join(re.escape(token) for token in sorted(tokens, key=len, reverse=True))
    pattern = re.compile(r"(?<![A-Za-z0-9_.-])(?P<token>" + alternatives
                         + r")(?:\.git)?(?![A-Za-z0-9_.-])", re.I)
    evidence: dict[str, dict] = {}
    for path in _files(snapshot):
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\0" in raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        relative = path.relative_to(snapshot).as_posix()
        for number, line in enumerate(text.splitlines(), 1):
            for match in pattern.finditer(line):
                token = match.group("token").casefold()
                target = tokens.get(token)
                if not target or target == repo:
                    continue
                kind = _kind_for(token, relative, target)
                confidence = _confidence_for(token, relative)
                entry = evidence.setdefault(target, {
                    "kind": kind, "confidence": confidence, "evidence": []})
                rank = {"low": 0, "medium": 1, "high": 2}
                kind_rank = {"shared-library": 0, "contract": 1, "deployment": 2,
                             "auth-proxy": 3, "runtime-backend": 3}
                stronger_kind = kind_rank.get(kind, 0) > kind_rank.get(entry["kind"], 0)
                if rank[confidence] > rank[entry["confidence"]] \
                        or (rank[confidence] == rank[entry["confidence"]] and stronger_kind):
                    entry["confidence"] = confidence
                    entry["kind"] = kind
                if len(entry["evidence"]) < MAX_EVIDENCE:
                    snippet = line.strip()[:180]
                    item = f"{relative}:{number} {snippet}"
                    if item not in entry["evidence"]:
                        entry["evidence"].append(item)
    edges = []
    for target, entry in sorted(evidence.items()):
        edges.append({
            "from": repo,
            "to": target,
            "kind": entry["kind"],
            "direction": "outbound",
            "validation": "static",
            "surfaces": [],
            "source": "inferred",
            "confidence": entry["confidence"],
            "evidence": entry["evidence"],
        })
        if len(edges) >= MAX_INFERRED:
            break
    return edges


def merge(declared: dict, inferred_edges: list[dict] | dict) -> list[dict]:
    """Declared edges win; suppressed pairs disappear from the graph."""
    if isinstance(inferred_edges, dict):
        inferred_edges = [edge for edges in inferred_edges.values() for edge in edges]
    suppressed = {(item["from"], item["to"]) for item in declared["suppress"]}
    declared_pairs = {(edge["from"], edge["to"]) for edge in declared["edges"]}
    result = []
    for edge in inferred_edges:
        pair = (edge["from"], edge["to"])
        if pair in suppressed or pair in declared_pairs:
            continue
        result.append({**edge, "source": "inferred"})
    for edge in declared["edges"]:
        if (edge["from"], edge["to"]) in suppressed:
            continue
        result.append({**edge, "source": "declared"})
    return result


def context_for(edges: list[dict], repo: str, depth: int = 1) -> list[dict]:
    """Return the related repositories around one scan target."""
    if depth < 1:
        return []
    adjacency: dict[str, list[tuple[str, dict]]] = {}
    for edge in edges:
        adjacency.setdefault(edge["from"], []).append((edge["to"], edge))
        adjacency.setdefault(edge["to"], []).append((edge["from"], edge))

    def relative(edge: dict) -> str:
        direction = edge.get("direction", "outbound")
        if direction == "bidirectional":
            return "bidirectional"
        if edge["from"] == repo:
            return direction
        if edge["to"] == repo:
            return "inbound" if direction == "outbound" else "outbound"
        return "transitive"

    found: dict[str, dict] = {}
    frontier = [(repo, 0)]
    seen = {repo}
    while frontier:
        current, level = frontier.pop(0)
        if level >= depth:
            continue
        for other, edge in adjacency.get(current, []):
            if other == repo:
                continue
            item = found.setdefault(other, {
                "repo": other,
                "kind": edge["kind"],
                "direction": relative(edge),
                "depth": level + 1,
                "edges": [],
            })
            if edge not in item["edges"]:
                item["edges"].append(edge)
            if other not in seen:
                seen.add(other)
                frontier.append((other, level + 1))
    for item in found.values():
        item["edges"].sort(key=lambda edge: (edge["from"], edge["to"]))
    return sorted(found.values(), key=lambda item: (item["depth"], item["repo"]))


def resolve(config_path: Path, data_root: Path, repo: str,
            snapshot: Path | None = None, depth: int = 1) -> dict:
    declared = load(config_path)
    inferred = []
    if snapshot is not None:
        pool = set()
        repos_file = Path(data_root) / "config/repos.txt"
        try:
            pool = set(repo_config.parse(repos_file.read_text(encoding="utf-8")))
        except (OSError, UnicodeError):
            pass
        known = pool | {edge["from"] for edge in declared["edges"]} \
            | {edge["to"] for edge in declared["edges"]} | set(declared["aliases"].values()) | {repo}
        inferred = infer(snapshot, repo, known, declared["aliases"])
        save_inferred(data_root, repo, inferred)
    edges = merge(declared, inferred)
    return {
        "repo": repo,
        "declared": declared["edges"],
        "inferred": inferred,
        "edges": edges,
        "context": context_for(edges, repo, depth),
        "aliases": declared["aliases"],
    }


def summary(config_path: Path, data_root: Path, repos: list[str], depth: int = 1) -> dict:
    declared = load(config_path)
    inferred = load_inferred(data_root)
    result = {}
    all_edges = merge(declared, inferred)
    for repo in repos:
        own = [edge for edge in all_edges if edge["from"] == repo or edge["to"] == repo]
        result[repo] = {
            "edges": own,
            "context": context_for(all_edges, repo, depth),
            "aliases": declared["aliases"],
        }
    return result


def safe_name(repo: str) -> str:
    return repo.replace("/", "-").replace(".", "-")


_safe_name = safe_name


def _clone_lock(targets: Path, repo: str):
    locks = targets / ".locks"
    locks.mkdir(parents=True, exist_ok=True)
    return (locks / (_safe_name(repo) + ".lock")).open("a")


def ensure_clone(repo: str, targets_dir: Path, github_url: str, depth: int = 1) -> Path:
    targets_dir = Path(targets_dir)
    targets_dir.mkdir(parents=True, exist_ok=True)
    dest = targets_dir / _safe_name(repo)
    shallow = ["--depth", str(depth)] if depth and depth > 0 else []
    with _clone_lock(targets_dir, repo) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if dest.exists() and not (dest / ".git").is_dir():
            shutil_rmtree(dest) if dest.is_dir() else dest.unlink()
        if (dest / ".git").is_dir():
            subprocess.run(["git", "-C", str(dest), "fetch", "--quiet", *shallow,
                            "origin", "HEAD"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(dest), "reset", "--quiet", "--hard", "FETCH_HEAD"],
                           check=True, capture_output=True)
        else:
            subprocess.run(["git", "clone", "--quiet", *shallow,
                            f"{github_url.rstrip('/')}/{repo}.git", str(dest)],
                           check=True, capture_output=True)
    return dest


def _extract_archive(clone: Path, dest: Path) -> None:
    data = subprocess.run(["git", "-C", str(clone), "archive", "--format=tar", "HEAD"],
                          check=True, capture_output=True).stdout
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        members = []
        for member in archive.getmembers():
            target = (dest / member.name).resolve()
            if dest.resolve() not in target.parents and target != dest.resolve():
                raise RelationError("related repository archive contains an unsafe path")
            if (member.issym() or member.islnk()) and (
                    member.linkname.startswith("/") or ".." in Path(member.linkname).parts):
                raise RelationError("related repository archive contains an unsafe link")
            members.append(member)
        try:
            archive.extractall(dest, members=members, filter="data")
        except TypeError:
            archive.extractall(dest, members=members)


def _layout(root: Path) -> list[str]:
    try:
        names = sorted(item.name + ("/" if item.is_dir() else "")
                       for item in root.iterdir() if not item.name.startswith(".git"))
    except OSError:
        return []
    return names[:16]


def render_note(index: dict) -> str:
    repos = index.get("repos") or []
    lines = [
        "# Related repositories (context only)",
        "",
        f"Primary target: `src/` (`{index.get('target', 'unknown')}`). Only this tree may produce findings.",
        "",
        "The directories under `context/` are read-only reference checkouts of repositories that",
        "interact with the target. Do not modify them and do not create findings against them.",
        "Use them to check whether a suspected issue is reachable, already mitigated, or owned by",
        "another repository.",
        "",
    ]
    if not repos:
        lines += ["No related repositories were resolved for this run.", ""]
        return "\n".join(lines)
    lines += ["| Repository | Relation | Kind | Commit | Validation |", "| --- | --- | --- | --- | --- |"]
    for item in repos:
        lines.append(
            f"| `{item['repo']}` | {item.get('direction', 'outbound')} | {item.get('kind', '')} "
            f"| `{(item.get('commit') or '')[:12]}` | {item.get('validation', 'static')} |")
    lines += ["", "## How to use this context", "",
              "- Cite related code as `context/<owner>/<name>/path:line`.",
              "- Add `related_repos: [owner/name]` and `cross_repo: true` to a finding that crosses a boundary.",
              "- In counter-analysis, check the related side's validation, authentication and authorization.",
              "- If the fix belongs in the related repository, add `suggested_owner: owner/name`.",
              ""]
    for item in repos:
        root = Path(index.get("work", "")) / "context" / item["repo"]
        lines += [f"## {item['repo']}", "",
                  f"- Path: `context/{item['repo']}/`",
                  f"- Relation: {item.get('direction', 'outbound')} ({item.get('kind', '')})",
                  f"- Commit: `{item.get('commit', '')}`"]
        edge = item.get("edge") or {}
        if edge.get("surfaces"):
            lines.append("- Surfaces: " + ", ".join(f"`{value}`" for value in edge["surfaces"]))
        if edge.get("notes"):
            lines.append("- Notes: " + edge["notes"])
        if item.get("runtime_url"):
            lines.append(f"- Runtime service (from the sandbox): `{item['runtime_url']}`")
        if item.get("runtime_host_url"):
            lines.append(f"- Runtime service (from the host): `{item['runtime_host_url']}`")
        layout = _layout(root) if root.is_dir() else []
        if layout:
            lines.append("- Layout: " + ", ".join(f"`{name}`" for name in layout))
        lines.append("")
    return "\n".join(lines)


def write_note(work: Path, index: dict) -> Path:
    work = Path(work)
    index = {**index, "work": str(work)}
    path = work / "itemdb/notes/related-repositories.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_text(path, render_note(index) + "\n")
    return path


def read_index(work: Path) -> dict:
    try:
        data = json.loads((Path(work) / "context/index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def materialize(config_path: Path, data_root: Path, repo: str, work: Path,
                clones_dir: Path, github_url: str, depth: int = 1,
                clone_depth: int = 1, max_repos: int = MAX_CONTEXT) -> dict:
    work = Path(work)
    if (work / "context").exists():
        shutil_rmtree(work / "context")
    plan = resolve(config_path, data_root, repo, snapshot=work / "src", depth=depth)
    resolved = plan["context"]
    context = resolved[:max(0, max_repos)]
    index = {"target": repo, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "repos": []}
    for item in context:
        clone = ensure_clone(item["repo"], clones_dir, github_url, clone_depth)
        commit = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True).stdout.strip()
        dest = work / "context" / item["repo"]
        if dest.exists():
            shutil_rmtree(dest)
        _extract_archive(clone, dest)
        edge = item["edges"][0] if item["edges"] else {}
        index["repos"].append({
            "repo": item["repo"],
            "commit": commit,
            "kind": item["kind"],
            "direction": item["direction"],
            "depth": item["depth"],
            "validation": edge.get("validation", "static"),
            "edge": edge,
        })
    _atomic_text(work / "context/index.json",
                 json.dumps(index, indent=2, sort_keys=True) + "\n")
    note_path = work / "itemdb/notes/related-repositories.md"
    if index["repos"]:
        note = write_note(work, index)
    else:
        note = None
        try:
            note_path.unlink()
        except OSError:
            pass
    return {"repo": repo, "repos": index["repos"], "note": str(note) if note else "",
            "truncated": max(0, len(resolved) - len(context)),
            "plan": plan, "work": str(work)}


def shutil_rmtree(path: Path) -> None:
    import shutil
    shutil.rmtree(path)


def _print(data) -> None:
    print(json.dumps(data, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--config", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)

    resolve_parser = sub.add_parser("resolve", help="infer and merge the graph for one target")
    resolve_parser.add_argument("--repo", required=True)
    resolve_parser.add_argument("--snapshot", type=Path)
    resolve_parser.add_argument("--depth", type=int, default=1)
    resolve_parser.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    materialize_parser = sub.add_parser("materialize", help="checkout related repositories under context/")
    materialize_parser.add_argument("--repo", required=True)
    materialize_parser.add_argument("--work", type=Path, required=True)
    materialize_parser.add_argument("--clones-dir", type=Path)
    materialize_parser.add_argument("--github-url", default="https://github.com")
    materialize_parser.add_argument("--depth", type=int, default=1,
                                    help="graph hops to include as context")
    materialize_parser.add_argument("--clone-depth", type=int, default=1)
    materialize_parser.add_argument("--max-repos", type=int, default=MAX_CONTEXT)
    materialize_parser.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    summary_parser = sub.add_parser("summary", help="print the graph for the dashboard")
    summary_parser.add_argument("--repo", action="append")
    summary_parser.add_argument("--depth", type=int, default=1)

    note_parser = sub.add_parser("note", help="render the context note from an index")
    note_parser.add_argument("--index", type=Path, required=True)
    note_parser.add_argument("--work", type=Path, required=True)

    args = parser.parse_args(argv)
    root = args.data_root.resolve()
    config = args.config or default_path(root / "config/repos.txt")
    try:
        if args.command == "resolve":
            _print(resolve(config, root, repo_config.normalize(args.repo),
                           snapshot=args.snapshot, depth=args.depth))
        elif args.command == "materialize":
            clones = args.clones_dir or root / "state/context-clones"
            _print(materialize(config, root, repo_config.normalize(args.repo), args.work,
                               clones, args.github_url, args.depth, args.clone_depth,
                               args.max_repos))
        elif args.command == "summary":
            repos = args.repo or []
            _print(summary(config, root, [repo_config.normalize(repo) for repo in repos],
                           args.depth))
        elif args.command == "note":
            index = json.loads(args.index.read_text(encoding="utf-8"))
            print(write_note(args.work, index))
    except RelationError as exc:
        parser.exit(2, f"relations: {exc}\n")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"relations: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
