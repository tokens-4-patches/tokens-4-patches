"""Run the defensive patch agent in a private, pinned OpenCode workspace."""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path, PurePosixPath

import model_config
import providers

AGENT = "private-patch"
MAX_FILE = 48 * 1024
MAX_SNAPSHOT = 24 * 1024 * 1024
MAX_ARTIFACT = 128 * 1024
MAX_REPLY = 4000
MAX_TITLE = 120
MAX_PR_BODY = 6000
SOURCE_SUFFIXES = set(".astro .c .cc .cjs .cpp .cs .cts .go .h .hpp .java .js .json .jsx .kt .mjs .mts .php .py .rb .rs .svelte .swift .toml .ts .tsx .vue .yaml .yml".split())
CONTEXT_FILES = {"Makefile", "Dockerfile"}
OUTPUT_DIRS = {"dist", "node_modules", "vendor"}
SESSION_ID = re.compile(r"ses_[A-Za-z0-9]+")


class NeedsReview(Exception):
    """The worker could not produce a defensible patch artifact."""


class AgentUnavailable(OSError):
    """A retryable error with a safe message for the private findings view."""


def git(directory, *args, token=None, data=None):
    env = {"PATH": os.defpath, "HOME": str(directory), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"}
    if token:
        auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="http.extraHeader",
                   GIT_CONFIG_VALUE_0=f"Authorization: Basic {auth}",
                   GIT_CONFIG_KEY_1="http.followRedirects", GIT_CONFIG_VALUE_1="false")
    try:
        return subprocess.run(["git", *args], cwd=directory, env=env, input=data,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              check=True, timeout=90).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        if args[0] == "push":
            raise AgentUnavailable("Git could not publish the patch branch to the private fork.") from None
        raise AgentUnavailable("Could not read the pinned advisory fork through Git.") from None


def tracked_files(directory, revision):
    entries = []
    size = 0
    for record in git(directory, "ls-tree", "-rlz", revision).split(b"\0"):
        if not record:
            continue
        metadata, name = record.split(b"\t", 1)
        mode, kind, blob, length = metadata.split()
        if kind != b"blob" or mode != b"100644":
            continue
        try:
            path = PurePosixPath(name.decode("utf-8"))
        except UnicodeDecodeError:
            continue
        if path.is_absolute() or any(part.startswith(".") or part in OUTPUT_DIRS for part in path.parts):
            continue
        if path.suffix.lower() not in SOURCE_SUFFIXES | {".md"} and path.name not in CONTEXT_FILES:
            continue
        length = int(length)
        if not 0 < length <= MAX_FILE:
            continue
        size += length
        if size > MAX_SNAPSHOT or len(entries) >= 6000:
            raise NeedsReview("The tracked sources exceed the patch agent's snapshot budget.")
        entries.append((path, blob, length))
    return entries


def materialize(directory, revision, target):
    entries = tracked_files(directory, revision)
    if not entries:
        raise NeedsReview("The private fork has no supported tracked source at this revision.")
    objects = git(directory, "cat-file", "--batch", data=b"".join(blob + b"\n" for _, blob, _ in entries))
    offset = 0
    for path, blob, length in entries:
        end = objects.index(b"\n", offset)
        if objects[offset:end] != blob + b" blob " + str(length).encode():
            raise ValueError("The pinned Git blob changed while creating the snapshot.")
        offset = end + 1
        content = objects[offset:offset + length]
        if len(content) != length or objects[offset + length:offset + length + 1] != b"\n":
            raise ValueError("The pinned Git blob was incomplete.")
        offset += length + 1
        if b"\0" in content:
            continue
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            continue
        file = target / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)


def snapshot(job_dir, token, fork, revision, brief):
    workspace = job_dir / "workspace"
    if workspace.is_dir():
        return workspace
    with tempfile.TemporaryDirectory(dir=job_dir) as scratch:
        staging = Path(scratch)
        objects = staging / "objects"
        fetch_revision(objects, token, fork, revision)
        checkout = staging / "workspace"
        checkout.mkdir()
        git(checkout, "init", "--quiet")  # Keep OpenCode's project boundary inside this snapshot.
        materialize(objects, revision, checkout / "source")
        (checkout / "brief.json").write_text(brief, encoding="utf-8")
        checkout.rename(workspace)
    return workspace


def fetch_revision(directory, token, fork, revision):
    directory.mkdir(exist_ok=True, mode=0o700)
    git(directory, "init", "--bare", "--quiet")
    git(directory, "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules",
        f"https://github.com/{fork}.git", revision, token=token)
    if git(directory, "rev-parse", "FETCH_HEAD").decode().strip() != revision:
        raise ValueError("The fetched private fork does not match the pinned revision.")


def recorded_events(events):
    try:
        with events.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    yield event
    except FileNotFoundError:
        pass


def last_session(events):
    session = None
    for event in recorded_events(events):
        value = event.get("sessionID")
        if isinstance(value, str) and SESSION_ID.fullmatch(value):
            session = value
    return session


def run(job_dir, workspace, binary, key, model, message, *, lock_fd=None):
    artifact = workspace / "proposal.json"
    permissions = {"*": "deny", "read": "allow", "glob": "allow", "grep": "allow",
                   "edit": {"*": "deny", str(artifact): "allow", "proposal.json": "allow"},
                   "external_directory": "deny"}
    agent_prompt = Path(__file__).with_name("patch-agent.md").read_text(encoding="utf-8")
    config = {"permission": permissions, "agent": {AGENT: {"mode": "primary", "prompt": agent_prompt}}, "plugin": []}
    # Only the key of the model's provider reaches the session, under the
    # name OpenCode reads for it (ZHIPU_API_KEY for the Z.AI Coding Plan).
    model = model_config.normalize(model)
    if not model:
        raise ValueError("expected provider/model")
    model_config.check_chain_allowed([model])
    env = {"PATH": os.defpath, "HOME": str(job_dir), providers.PROVIDERS[model_config.parse(model)[0]].key_env: key,
           "OPENCODE_CONFIG_CONTENT": json.dumps(config), "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}
    for name in ("data", "config", "state", "cache"):
        env[f"XDG_{name.upper()}_HOME"] = str(job_dir / name)
    events = job_dir / "events.jsonl"
    session = last_session(events)
    command = [str(binary.resolve()), "run", "--pure", "--format", "json", "--dir", str(workspace),
               "--agent", AGENT, "--model", model, "--title", "Private patch"]
    if session:
        command.extend(["--session", session])
    try:
        with events.open("ab") as stream:
            stream.write(b"\n")
            stream.flush()
            subprocess.run([*command, message], cwd=workspace, env=env, stdin=subprocess.DEVNULL,
                           stdout=stream, stderr=subprocess.DEVNULL, check=True, timeout=360,
                           pass_fds=() if lock_fd is None else (lock_fd,))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        if not artifact.is_file():
            raise AgentUnavailable("The OpenCode patch session stopped before writing a proposal.") from None


def valid_reply(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if (not value or len(value) > MAX_REPLY or "\0" in value
            or "<!-- t4p-revision:" in value
            or any(ord(char) < 32 and char not in "\n\t" for char in value)):
        return None
    return value


def valid_title(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if (not value or len(value) > MAX_TITLE or "\0" in value or "\n" in value or "\r" in value
            or "<!-- t4p-" in value or any(ord(char) < 32 for char in value)):
        return None
    return value


def valid_pr_body(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if (not value or len(value) > MAX_PR_BODY or "\0" in value
            or "<!-- t4p-" in value or any(ord(char) < 32 and char not in "\n\t" for char in value)):
        return None
    return value


def saved_reply(job_dir):
    try:
        data = json.loads((job_dir / "workspace/proposal.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    return valid_reply(data.get("reply")) if isinstance(data, dict) else None


def saved_meta(job_dir):
    try:
        data = json.loads((job_dir / "workspace/proposal.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    meta = {}
    title, body = valid_title(data.get("title")), valid_pr_body(data.get("body"))
    if title is not None:
        meta["title"] = title
    if body is not None:
        meta["body"] = body
    return meta


def read_artifact(workspace, events):
    artifact = workspace / "proposal.json"
    if artifact.is_symlink() or not artifact.is_file():
        raise ValueError("The patch agent did not write a proposal artifact.")
    try:
        with artifact.open("rb") as file:
            data = file.read(MAX_ARTIFACT + 1)
        if len(data) > MAX_ARTIFACT:
            raise ValueError
        result = json.loads(data)
        if isinstance(result, dict) and set(result) == {"needs_review"} and result["needs_review"] is True:
            raise NeedsReview("The patch agent could not establish a fix from the tracked source.")
        if (not isinstance(result, dict) or not set(result)
                or set(result) - {"edits", "reply", "title", "body"}):
            raise ValueError
        reply = result.get("reply")
        if "reply" in result:
            reply = valid_reply(reply)
            if reply is None:
                raise ValueError
        if "title" in result and valid_title(result.get("title")) is None:
            raise ValueError
        if "body" in result and valid_pr_body(result.get("body")) is None:
            raise ValueError
        edits = result.get("edits", [])
        if not isinstance(edits, list) or len(edits) > 12:
            raise ValueError
        if not edits:
            if reply is None:
                raise ValueError
            return {}, reply
        originals = {}
        changed = {}
        inspected = set()
        for event in recorded_events(events):
            if event.get("type") != "tool_use" or event.get("part", {}).get("tool") != "read":
                continue
            state = event["part"].get("state", {})
            path = state.get("input", {}).get("filePath")
            if state.get("status") == "completed" and isinstance(path, str):
                inspected.add((workspace / path).resolve())
        normalized = []
        for edit in edits:
            declared, before, after = edit["path"], edit["before"], edit["after"]
            relative = PurePosixPath(declared)
            if (str(relative) != declared or relative.is_absolute()
                    or (relative.suffix.lower() not in SOURCE_SUFFIXES and relative.name not in CONTEXT_FILES)
                    or any(part.startswith(".") or part in OUTPUT_DIRS for part in relative.parts)
                    or not isinstance(before, str) or not before or not isinstance(after, str) or "\0" in after):
                raise ValueError
            # Older snapshots were rooted below the scan target's src/ directory,
            # so an advisory path such as src/Dockerfile may be source/Dockerfile.
            actual = relative
            exact = workspace / "source" / relative
            if not exact.exists() and relative.parts and relative.parts[0] == "src" and len(relative.parts) > 1:
                stripped = PurePosixPath(*relative.parts[1:])
                if (workspace / "source" / stripped).exists():
                    actual = stripped
            normalized.append((str(actual), before, after))
        for path, before, after in normalized:
            if path not in originals:
                file = workspace / "source" / PurePosixPath(path)
                if file not in inspected or file.resolve() != file or file.stat().st_size > MAX_FILE:
                    raise ValueError
                originals[path] = file.read_bytes().decode("utf-8")
                changed[path] = originals[path]
            start = changed[path].find(before)
            if start < 0 or start != changed[path].rfind(before):
                raise ValueError
            changed[path] = changed[path].replace(before, after, 1)
        changed = {path: content for path, content in changed.items() if content != originals[path]}
        if not changed or any(len(content.encode()) > 2 * MAX_FILE for content in changed.values()):
            raise ValueError
        for path, content in changed.items():
            if path.endswith(".py"):
                compile(content, path, "exec", dont_inherit=True)
            elif path.endswith(".json"):
                json.loads(content)
        return changed, reply
    except (OSError, ValueError, KeyError, TypeError, SyntaxError, AttributeError):
        raise ValueError("The proposal contains invalid edits or fails static checks.") from None


def read_proposal(workspace, events):
    return read_artifact(workspace, events)[0]


def read_revision(workspace, events):
    changed, reply = read_artifact(workspace, events)
    if reply is None:
        raise ValueError("The revision must include a reply for the maintainer.")
    return changed


def propose(state, token, key, model, repo, ghsa, fork, revision, notes, context):
    brief = json.dumps({"repo": repo, "advisory": ghsa, "revision": revision,
                        "remediation_notes": notes, "codecome_notes": context}, sort_keys=True)
    identity = hashlib.sha256(json.dumps([fork, brief]).encode()).hexdigest()
    job_dir = state / "patch-agents" / identity
    job_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (job_dir / "agent.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AgentUnavailable("The previous OpenCode patch session is still running.") from None
        return propose_locked(job_dir, state, token, key, model, fork, revision, brief, lock.fileno())


def find_binary(state):
    return next((path for path in (Path(os.environ.get("OPENCODE_V1_BIN") or state / "bin/opencode"),
                                  Path("/usr/local/bin/opencode1"), Path.home() / ".opencode-v1/bin/opencode")
                 if path.is_file() and os.access(path, os.X_OK)), None)


def propose_locked(job_dir, state, token, key, model, fork, revision, brief, lock_fd):
    workspace = snapshot(job_dir, token, fork["name"], revision, brief)
    binary = find_binary(state)
    artifact = workspace / "proposal.json"
    if not artifact.exists():
        if binary is None:
            raise AgentUnavailable("The OpenCode 1.x runtime is not installed.")
        run(job_dir, workspace, binary, key, model,
            "Read brief.json, investigate the pinned source, and write proposal.json.", lock_fd=lock_fd)
    try:
        edits = read_proposal(workspace, job_dir / "events.jsonl")
        if not edits:
            raise ValueError("A new proposal must include at least one edit.")
        return edits, saved_meta(job_dir)
    except ValueError as exc:
        if binary is None:
            raise AgentUnavailable("The OpenCode 1.x runtime is not installed.") from None
        artifact.unlink(missing_ok=True)
        run(job_dir, workspace, binary, key, model,
            f"{exc} Review the tracked files and write a valid proposal.json.", lock_fd=lock_fd)
        try:
            edits = read_proposal(workspace, job_dir / "events.jsonl")
            if not edits:
                raise ValueError
            return edits, saved_meta(job_dir)
        except ValueError:
            raise NeedsReview("The OpenCode proposal failed validation after repair.") from None


def saved_proposal(job_dir):
    """Read and validate the proposal currently saved in an agent directory."""
    return read_proposal(job_dir / "workspace", job_dir / "events.jsonl")


def revise(state, job_dir, key, model, message, *, binary=None):
    """Continue an existing proposal's session with maintainer feedback.

    The old artifact is moved aside first so the agent must write a complete
    replacement. If the revision does not produce a valid artifact, the old
    proposal is restored byte-for-byte.
    """
    workspace = job_dir / "workspace"
    artifact = workspace / "proposal.json"
    if artifact.is_symlink() or not artifact.is_file():
        raise NeedsReview("There is no saved proposal to revise.")
    binary = binary or find_binary(state)
    if binary is None:
        raise AgentUnavailable("The OpenCode 1.x runtime is not installed.")
    with (job_dir / "agent.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AgentUnavailable("The previous OpenCode patch session is still running.") from None
        return revise_locked(job_dir, workspace, binary, key, model, message, lock.fileno())


def revise_locked(job_dir, workspace, binary, key, model, message, lock_fd):
    artifact = workspace / "proposal.json"
    backup = workspace / "proposal.previous.json"
    backup.unlink(missing_ok=True)
    try:
        artifact.replace(backup)
    except OSError:
        raise NeedsReview("The saved proposal could not be moved aside for revision.") from None
    events = job_dir / "events.jsonl"
    try:
        run(job_dir, workspace, binary, key, model, message, lock_fd=lock_fd)
        try:
            return read_proposal(workspace, events)
        except ValueError as exc:
            artifact.unlink(missing_ok=True)
            run(job_dir, workspace, binary, key, model,
                f"{exc} Address the maintainer feedback and write a complete proposal.json.",
                lock_fd=lock_fd)
            return read_proposal(workspace, events)
    except (NeedsReview, AgentUnavailable, ValueError, OSError):
        artifact.unlink(missing_ok=True)
        try:
            backup.replace(artifact)
        except OSError:
            raise NeedsReview("The previous proposal could not be restored.") from None
        raise
