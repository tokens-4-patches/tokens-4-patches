import base64
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import security_route


def not_found():
    return urllib.error.HTTPError("https://api.github.com", 404, "Not Found", {}, None)


class SecurityRouteTest(unittest.TestCase):
    repo = "owner/project"

    def inspect(self, metadata, reporting, contents=None):
        def fake(token, repo, endpoint, payload=None):
            if endpoint == "":
                return metadata
            if endpoint == "/private-vulnerability-reporting":
                return reporting
            if endpoint.startswith("/contents/"):
                if contents is None:
                    raise not_found()
                return contents
            self.fail(f"Unexpected endpoint: {endpoint}")

        with patch.object(security_route, "github", side_effect=fake):
            return security_route.inspect("token", self.repo)

    def test_private_reporting_needs_no_fallback(self):
        route = self.inspect({"private": False}, {"enabled": True})
        self.assertEqual(route, {"status": "private_reporting"})

    def test_a_security_policy_is_followed_instead_of_opening_an_issue(self):
        policy = {"type": "file", "encoding": "base64", "html_url": "https://github.com/owner/project/security/policy",
                  "content": base64.b64encode(b"Email security@example.test").decode()}
        route = self.inspect({"private": False, "has_issues": True}, {"enabled": False}, policy)
        self.assertEqual(route["status"], "policy")
        self.assertEqual(route["policy_url"], "https://github.com/owner/project/security/policy")

    def test_no_channel_is_recorded_without_an_issue(self):
        route = self.inspect({"private": False, "has_issues": False, "has_discussions": False},
                             {"enabled": False})
        self.assertEqual(route, {"status": "no_channel", "has_issues": False, "has_discussions": False})

    def test_an_enablement_issue_is_opened_when_issues_are_available(self):
        route = self.inspect({"private": False, "has_issues": True}, {"enabled": False})
        self.assertEqual(route["status"], "public_notice")
        with patch.object(security_route, "github", return_value={
                "number": 3, "html_url": "https://github.com/owner/project/issues/3"}) as send:
            issue = security_route.notify("token", self.repo, route)
        self.assertEqual(issue, {"number": 3, "url": "https://github.com/owner/project/issues/3"})
        self.assertEqual(send.call_args.args[2], "/issues")
        self.assertNotIn("example", send.call_args.args[3]["body"])

    def test_private_or_inactive_repositories_are_not_contacted(self):
        self.assertEqual(self.inspect({"private": True}, {"enabled": False}), {"status": "unavailable"})
        self.assertEqual(self.inspect({"private": False, "archived": True}, {"enabled": False}),
                         {"status": "inactive"})


if __name__ == "__main__":
    unittest.main()
