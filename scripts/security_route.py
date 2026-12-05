"""Find out how a public repository accepts security reports."""
from __future__ import annotations

import base64
import urllib.error
from urllib.parse import quote

from remediate import github

POLICY_PATHS = (".github/SECURITY.md", "SECURITY.md", "docs/SECURITY.md")
GUIDE_URL = ("https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/"
             "configure-vulnerability-reporting/configure-for-a-repository")
ISSUE_TITLE = "Enable private vulnerability reporting for security reports"
ISSUE_BODY = (
    "A security finding is ready to report privately, but private vulnerability reporting is not "
    f"enabled for this repository. A repository admin can enable it in Settings -> Code security -> "
    f"Private vulnerability reporting: {GUIDE_URL}\n\n"
    "This public issue intentionally contains no vulnerability details. Once reporting is enabled, "
    "the finding can be submitted privately."
)


def optional(token, repo, endpoint):
    try:
        return github(token, repo, endpoint)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        exc.close()
        return None


def policy(token, repo):
    owner = repo.split("/", 1)[0]
    for candidate in (repo, f"{owner}/.github"):
        for path in POLICY_PATHS:
            data = optional(token, candidate, f"/contents/{quote(path, safe='/')}")
            if not isinstance(data, dict) or data.get("type") != "file":
                continue
            text = ""
            content = data.get("content")
            if data.get("encoding") == "base64" and isinstance(content, str):
                try:
                    text = base64.b64decode(content).decode("utf-8", errors="replace")
                except (ValueError, TypeError):
                    text = ""
            url = data.get("html_url") if isinstance(data.get("html_url"), str) else None
            return {"path": f"{candidate}/{path}", "url": url, "text": text[:4000]}
    return None


def inspect(token, repo):
    metadata = github(token, repo, "")
    if not isinstance(metadata, dict):
        raise ValueError("GitHub returned invalid repository metadata.")
    if metadata.get("private") is not False:
        return {"status": "unavailable"}
    if metadata.get("archived") is True or metadata.get("disabled") is True:
        return {"status": "inactive"}
    reporting = github(token, repo, "/private-vulnerability-reporting")
    enabled = reporting.get("enabled") if isinstance(reporting, dict) else None
    if enabled is True:
        return {"status": "private_reporting"}
    if enabled is not False:
        return {"status": "unknown"}
    found = policy(token, repo)
    if found is not None:
        return {"status": "policy", "policy_path": found["path"], "policy_url": found["url"]}
    issues = metadata.get("has_issues") is True
    discussions = metadata.get("has_discussions") is True
    if not (issues or discussions):
        return {"status": "no_channel", "has_issues": False, "has_discussions": False}
    return {"status": "public_notice", "has_issues": issues, "has_discussions": discussions}


def notify(token, repo, route):
    """Open one public, detail-free issue when that is the repository's only channel."""
    if route.get("status") != "public_notice" or route.get("has_issues") is not True:
        return None
    issue = github(token, repo, "/issues", {"title": ISSUE_TITLE, "body": ISSUE_BODY})
    if not isinstance(issue, dict):
        raise ValueError("GitHub returned an invalid issue.")
    number, url = issue.get("number"), issue.get("html_url")
    if type(number) is not int or number <= 0 or not isinstance(url, str):
        raise ValueError("GitHub returned an invalid issue.")
    return {"number": number, "url": url}
