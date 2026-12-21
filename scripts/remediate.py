#!/usr/bin/env python3
"""Prepare and optionally publish a defensive fix for one accepted advisory."""
from __future__ import annotations

import argparse
import github_credential
import fcntl
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlencode

import github_rate
import model_config
import patch_agent
import patch_messages
import providers

REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")
GHSA = re.compile(r"GHSA-[23456789cfghjmpqrvwx]{4}(?:-[23456789cfghjmpqrvwx]{4}){2}")
SHA = re.compile(r"[0-9a-f]{40}")
SECTIONS = {"Summary", "Target context", "Affected code", "Root cause analysis", "Remediation idea"}
CREDIT_TYPES = frozenset({"analyst", "finder", "reporter", "coordinator", "remediation_developer",
                          "remediation_reviewer", "remediation_verifier", "tool", "sponsor", "other"})
TITLE = "Proposed security fix"
WAITING_FOR_FORK = "The report needs to be accepted and have a separate temporary private fork."
FORK_CREATING = "The temporary private fork is being created."


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def github(token, repo, endpoint, payload=None, method=None):
    return github_rate.repo_json(token, repo, endpoint, payload, method=method)


def repository(value):
    return isinstance(value, str) and REPO.fullmatch(value) and value.split("/")[1] not in (".", "..")


def object_id(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("GitHub returned an invalid commit ID.")
    return value


def fork_details(data, repo):
    """The advisory's validated temporary private fork, or None."""
    fork = data.get("private_fork") or {}
    name, fork_id = fork.get("full_name"), fork.get("id")
    if (fork.get("private") is True and repository(name) and name.casefold() != repo.casefold()
            and type(fork_id) is int and fork_id > 0):
        return {"name": name, "id": fork_id}
    return None


def advisory_ready(token, repo, ghsa):
    """Fetch an accepted draft advisory and its fork, which may not exist yet.

    The reporter of a privately reported vulnerability can create the
    temporary private fork once the report is accepted, so a missing fork is
    not an error here. Callers that need one use ``advisory`` instead.
    """
    data = github(token, repo, f"/security-advisories/{ghsa}")
    submission = data.get("submission") if isinstance(data, dict) else None
    if (not isinstance(data, dict) or data.get("ghsa_id") != ghsa or data.get("state") != "draft"
            or not isinstance(submission, dict) or submission.get("accepted") is not True):
        raise patch_agent.NeedsReview(WAITING_FOR_FORK)
    return data, fork_details(data, repo)


def request_fork(token, repo, ghsa):
    """Ask GitHub to create the advisory's temporary private fork.

    Forking is asynchronous, so the caller polls the advisory until the new
    fork appears. GitHub allows the reporter of an accepted private report to
    create it while they remain a collaborator on the advisory.
    """
    github(token, repo, f"/security-advisories/{ghsa}/forks", method="POST")


def verify_fork(token, fork):
    """Whether GitHub already exposes the temporary fork's repository."""
    metadata = github(token, fork["name"], "")
    return (isinstance(metadata, dict) and metadata.get("id") == fork["id"]
            and metadata.get("private") is True)


def advisory(token, repo, ghsa):
    data, fork = advisory_ready(token, repo, ghsa)
    if fork is None:
        raise patch_agent.NeedsReview(WAITING_FOR_FORK)
    return data, fork


def bot_login(token):
    """The login the worker token acts as, for advisory credits."""
    data = github_rate.api_json(token, "/user")
    login = data.get("login") if isinstance(data, dict) else None
    if not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.\[\]-]{0,99}", login):
        raise ValueError("GitHub returned an invalid login.")
    return login


def claim_credit(token, repo, ghsa, login=None):
    """Add the worker to the advisory's credits unless it is already there.

    GitHub replaces the whole credits array, so read the current one first.
    The worker reported the finding, so "reporter" is the matching credit type.
    """
    data = github(token, repo, f"/security-advisories/{ghsa}")
    if not isinstance(data, dict) or data.get("state") in ("closed", "withdrawn"):
        return False
    login = login or bot_login(token)
    credits = []
    for item in data.get("credits") or []:
        if (isinstance(item, dict) and isinstance(item.get("login"), str)
                and item.get("type") in CREDIT_TYPES):
            credits.append({"login": item["login"], "type": item["type"]})
    if any(item["login"].casefold() == login.casefold() for item in credits):
        return False
    github(token, repo, f"/security-advisories/{ghsa}",
           {"credits": credits + [{"login": login, "type": "reporter"}]}, method="PATCH")
    return True


def branch_sha(token, repo, branch, *, optional=False):
    try:
        branch = github(token, repo, f"/branches/{quote(branch, safe='')}")
    except urllib.error.HTTPError as exc:
        if not optional or exc.code != 404:
            raise
        exc.close()
        return None
    return object_id(branch["commit"]["sha"])


def pull_url(fork, pull):
    number = pull.get("number")
    if type(number) is not int or number <= 0:
        raise ValueError("GitHub returned an invalid pull request number.")
    return f"https://github.com/{fork}/pull/{number}"


def create_commit(objects, parent, edits, message=TITLE):
    patch_agent.git(objects, "read-tree", parent)
    index = bytearray()
    for path, content in edits.items():
        blob = patch_agent.git(objects, "hash-object", "-w", "--stdin", data=content.encode()).strip()
        index.extend(b"100644 " + blob + b"\t" + path.encode() + b"\0")
    patch_agent.git(objects, "update-index", "-z", "--index-info", data=bytes(index))
    tree = patch_agent.git(objects, "write-tree").decode().strip()
    commit = patch_agent.git(objects, "-c", "user.name=tokens-4-patches",
                             "-c", "user.email=tokens-4-patches@users.noreply.github.com",
                             "commit-tree", tree, "-p", parent, "-m", message).decode().strip()
    return object_id(commit)


def model_provider(model):
    """The provider a saved or explicit patch model runs on."""
    try:
        return providers.PROVIDERS[model_config.parse(model)[0]]
    except (ValueError, KeyError):
        return providers.PROVIDERS[model_config.DEFAULT_PROVIDER]


def run(directory, job, save, token, key, model, repo, ghsa, publish):
    data, fork = advisory(token, repo, ghsa)
    name = fork["name"]
    metadata = github(token, name, "")
    if metadata.get("id") != fork["id"] or metadata.get("private") is not True:
        raise patch_agent.NeedsReview("The temporary private fork could not be verified.")
    base = metadata.get("default_branch")
    if not isinstance(base, str) or not base:
        raise ValueError("The private fork has no default branch.")
    branch = f"tokens-4-patches/{ghsa.lower()}"
    existing_pull = github(token, name, "/pulls?" + urlencode({"state": "all", "head": f"{name.split('/')[0]}:{branch}"}))
    if existing_pull:
        return {"status": "pull_request_opened", "url": pull_url(name, existing_pull[0])}
    parent = branch_sha(token, name, base)
    open_pulls = "/pulls?" + urlencode({"state": "open", "base": base, "per_page": 1})
    if publish and github(token, name, open_pulls):
        raise patch_agent.NeedsReview("There is already an open pull request targeting the private fork's default branch.")
    new_identity = {"fork": fork, "base": base, "parent": parent}
    existing = branch_sha(token, name, branch, optional=True) if publish else None
    if existing and (any(job.get(field) != value for field, value in new_identity.items()) or existing != job.get("commit")):
        raise patch_agent.NeedsReview("The private patch branch already exists with different work.")
    if any(job.get(field) != value for field, value in new_identity.items()):
        job.clear()
        job.update(new_identity)
    objects = directory / f"git-{fork['id']}-{parent}"
    title = job.get("pr_title") or TITLE
    body = job.get("pr_body") or f"Defensive patch for {ghsa}. Source applicability was checked. Project tests were not run."
    if not publish or not job.get("commit"):
        if not key:
            raise patch_agent.NeedsReview(f"Set {model_provider(model).secret_env} to generate the patch proposal.")
        description = data.get("description") or ""
        sections = re.split(r"^## ([^\n]+)\n", description, flags=re.M)
        notes = {heading: text.strip()[:4000] for heading, text in zip(sections[1::2], sections[2::2]) if heading in SECTIONS}
        if not notes:
            raise patch_agent.NeedsReview("The advisory has no remediation sections to investigate.")
        save("preparing", "Investigating the tracked source")
        proposed = patch_agent.propose(directory, token, key, model, repo, ghsa, fork, parent, notes, {})
        edits, meta = proposed if isinstance(proposed, tuple) else (proposed, {})
        title = meta.get("title") or TITLE
        body = meta.get("body") or f"Defensive patch for {ghsa}. Source applicability was checked. Project tests were not run."
        job["pr_title"], job["pr_body"] = title, body
        if not publish:
            return {"status": "proposal_ready", "files": sorted(edits)}
        save("preparing", "Preparing the Git commit")
        patch_agent.fetch_revision(objects, token, name, parent)
        job["commit"] = create_commit(objects, parent, edits, title)
        save("preparing", "Commit saved; ready to publish")

    if (advisory(token, repo, ghsa)[1] != fork or github(token, name, "").get("default_branch") != base
            or branch_sha(token, name, base) != parent):
        raise patch_agent.NeedsReview("The advisory fork or its base changed while preparing the patch.")
    ref = f"refs/heads/{branch}"
    if existing is None:
        save("publishing", "Creating the private patch branch")
        patch_agent.git(objects, "push", f"--force-with-lease={ref}:",
                        f"https://github.com/{name}.git", f"{object_id(job['commit'])}:{ref}", token=token)
    if (advisory(token, repo, ghsa)[1] != fork or github(token, name, "").get("default_branch") != base
            or branch_sha(token, name, base) != parent
            or branch_sha(token, name, branch) != job["commit"]):
        raise patch_agent.NeedsReview("The private fork branches changed before PR creation.")
    if github(token, name, open_pulls):
        raise patch_agent.NeedsReview("There is already an open pull request targeting the private fork's default branch.")
    save("publishing", "Opening the private draft PR")
    pull = github(token, name, "/pulls", {"head": branch, "base": base, "draft": True,
                  "title": title, "body": body})
    return {"status": "pull_request_opened", "url": pull_url(name, pull)}


def publish_revision(directory, job, save, token, repo, ghsa, edits, meta=None):
    """Replace an existing draft PR branch with a validated revised proposal."""
    _, fork = advisory(token, repo, ghsa)
    name = fork["name"]
    metadata = github(token, name, "")
    if metadata.get("id") != fork["id"] or metadata.get("private") is not True:
        raise patch_agent.NeedsReview("The temporary private fork could not be verified.")
    base = metadata.get("default_branch")
    if not isinstance(base, str) or not base:
        raise ValueError("The private fork has no default branch.")
    branch = f"tokens-4-patches/{ghsa.lower()}"
    existing_pull = github(token, name, "/pulls?" + urlencode(
        {"state": "all", "head": f"{name.split('/')[0]}:{branch}"}))
    if not existing_pull:
        raise patch_agent.NeedsReview("The private draft pull request could not be found.")
    parent = branch_sha(token, name, base)
    current = branch_sha(token, name, branch)
    if not job.get("commit") or current != job["commit"]:
        raise patch_agent.NeedsReview("The private patch branch changed before the revision could be published.")
    if any(job.get(field) != value for field, value in
           (("fork", fork), ("base", base), ("parent", parent))):
        raise patch_agent.NeedsReview("The advisory fork or its base changed while revising the patch.")
    objects = directory / f"git-{fork['id']}-{parent}"
    patch_agent.fetch_revision(objects, token, name, parent)
    save("publishing", "Updating the private draft PR")
    title = (meta or {}).get("title") or job.get("pr_title") or TITLE
    commit = create_commit(objects, parent, edits, title)
    ref = f"refs/heads/{branch}"
    patch_agent.git(objects, "push", f"--force-with-lease={ref}:{current}",
                    f"https://github.com/{name}.git", f"{commit}:{ref}", token=token)
    if branch_sha(token, name, branch) != commit:
        raise patch_agent.NeedsReview("The revised private patch branch could not be verified.")
    number = existing_pull[0].get("number") if isinstance(existing_pull[0], dict) else None
    if isinstance(number, int) and number > 0 and isinstance(meta, dict):
        payload = {}
        if isinstance(meta.get("title"), str):
            payload["title"] = meta["title"]
            job["pr_title"] = meta["title"]
        if isinstance(meta.get("body"), str):
            payload["body"] = meta["body"]
            job["pr_body"] = meta["body"]
        if payload:
            github(token, name, f"/pulls/{number}", payload, method="PATCH")
    job["commit"] = commit
    job.pop("pending_publish", None)
    save("pull_request_opened", "Updated from maintainer feedback",
         url=pull_url(name, existing_pull[0]))
    return {"status": "pull_request_opened", "url": pull_url(name, existing_pull[0])}


def notify_status(token, directory, job, event, text):
    try:
        patch_messages.post_status(token, job["repo"], job["ghsa"], event, text,
                                   api=github_rate.api_json, state=directory.parent)
    except urllib.error.HTTPError as exc:
        exc.close()
    except (OSError, ValueError):
        pass


def status_text(result):
    status = result.get("status")
    if status == "pull_request_opened" and isinstance(result.get("url"), str):
        return f"Draft patch opened in the temporary private fork: {result['url']}"
    if status == "proposal_ready":
        return "Patch proposal prepared and saved locally."
    if status == "needs_review":
        return "Patch preparation paused. The saved work can be resumed after the blocking issue is resolved."
    if status == "retryable_error":
        return "Patch preparation hit a temporary error. It will be retried."
    return None


def start_job(directory, token, model, repo, ghsa, publish):
    """Run one patch job under its lock; used by the CLI and automatic discovery.

    ``model`` may be a resolved chain.  A candidate without a configured key is
    skipped, and a temporary provider failure moves to the next resolved model;
    only allowed subscription fallbacks reach the chain in the first place.
    """
    models = model_config.normalize_chain(model) if isinstance(model, (list, tuple)) else [model]
    status_file = directory / "job.json"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / "job.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "busy"}
        job = json.loads(status_file.read_text()) if status_file.is_file() else {}

        def save(status, step=None, **result):
            job.pop("retry_requested_at", None)
            job.update(repo=repo, ghsa=ghsa, status=status, step=step, **result)
            temp = status_file.with_suffix(".tmp")
            temp.write_text(json.dumps(job, indent=2) + "\n")
            temp.replace(status_file)

        try:
            save("preparing", "Checking the advisory")
            notify_status(token, directory, job, "started", "Working on it! :) Preparing a defensive patch proposal for this advisory.")
            last_error = None
            result = None
            for candidate in models:
                provider = model_provider(candidate)
                key = providers.key(provider)
                if not key:
                    last_error = patch_agent.NeedsReview(
                        f"Set {provider.secret_env} to generate the patch proposal.")
                    continue
                try:
                    result = run(directory, job, save, token, key, candidate, repo, ghsa, publish)
                    job["model"] = candidate
                    break
                except patch_agent.AgentUnavailable as exc:
                    last_error = exc
            if result is None:
                raise last_error if last_error is not None else patch_agent.NeedsReview(
                    "No allowed patch model is configured.")
        except patch_agent.NeedsReview as exc:
            result = {"status": "needs_review", "step": str(exc)}
        except urllib.error.HTTPError as exc:
            result = {"status": "retryable_error", "step": f"GitHub returned HTTP {exc.code} during {job.get('step') or 'advisory lookup'}."}
            exc.close()
        except patch_agent.AgentUnavailable as exc:
            result = {"status": "retryable_error", "step": str(exc)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            result = {"status": "retryable_error", "step": "Could not complete the recorded job step."}
        save(**result)
        text = status_text(result)
        if text is not None:
            notify_status(token, directory, job, f"result:{result['status']}", text)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", help="parent repository (owner/name)")
    parser.add_argument("ghsa", help="accepted GitHub advisory ID")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--publish", action="store_true", help="push the fix and open a draft PR in the private fork")
    mode.add_argument("--status", action="store_true", help="show the saved job status")
    parser.add_argument("--state", type=Path, default=Path("state"))
    parser.add_argument("--model", help="override the saved project and default patch models for this job")
    args = parser.parse_args()
    if not repository(args.repo) or not GHSA.fullmatch(args.ghsa):
        parser.error("expected owner/repo and a GHSA ID")
    github_rate.configure(args.state.resolve())
    identity = hashlib.sha256(f"{args.repo.casefold()}#{args.ghsa}".encode()).hexdigest()
    directory = args.state.resolve() / identity
    status_file = directory / "job.json"
    if args.status:
        print(status_file.read_text() if status_file.is_file() else '{"status": "not_started"}')
        return 0
    token = github_credential.worker_token()
    if not token:
        parser.error("save a GitHub token in the private dashboard or set GITHUB_TOKEN")
    try:
        models = model_config.patch_models(args.repo, args.model)
    except ValueError as exc:
        parser.error(str(exc))
    result = start_job(directory, token, models, args.repo, args.ghsa, args.publish)
    if result["status"] == "busy":
        print("This patch job is already running.", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0 if result["status"] in ("proposal_ready", "pull_request_opened") else 1


if __name__ == "__main__":
    raise SystemExit(main())
