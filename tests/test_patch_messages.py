import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import patch_messages


class PatchMessagesTest(unittest.TestCase):
    repo = "owner/project"
    ghsa = "GHSA-2345-6789-cfgh"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)

    def test_comments_come_from_advisory_and_every_pull_request_thread(self):
        job = {"repo": self.repo, "ghsa": self.ghsa,
               "fork": {"name": "owner/project-ghsa"},
               "url": "https://github.com/owner/project-ghsa/pull/1"}

        def item(number, body, **extra):
            return {"id": number, "body": body, "user": {"login": "maintainer"},
                    "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z", **extra}

        def api(token, path, payload=None):
            if "security-advisories" in path:
                return [item(1, "advisory")]
            if path.startswith("/repos/owner/project-ghsa/issues/"):
                return [item(2, "issue comment")]
            if path.startswith("/repos/owner/project-ghsa/pulls/") and "/comments" in path:
                return [item(3, "review comment")]
            if path.startswith("/repos/owner/project-ghsa/pulls/") and "/reviews" in path:
                return [{"id": 4, "body": "review body", "user": {"login": "maintainer"},
                         "submitted_at": "2026-01-01T00:00:00Z"}]
            return []

        found = patch_messages.comments("token", job, api=api)
        self.assertEqual([(item["id"], item["surface"], item["channel"]) for item in found],
                         [(1, "advisory", "advisory"), (2, "pr", "pr"),
                          (3, "pr", "pr_review_comment"), (4, "pr", "pr_review")])

    def test_pull_request_conversation_falls_back_to_graphql_when_issues_are_disabled(self):
        job = {"repo": self.repo, "ghsa": self.ghsa,
               "fork": {"name": "owner/project-ghsa"},
               "url": "https://github.com/owner/project-ghsa/pull/1"}

        def api(token, path, payload=None):
            if path.startswith("/repos/owner/project-ghsa/issues/"):
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
            if path == "/graphql":
                return {"data": {"repository": {"pullRequest": {"comments": {"nodes": [{
                    "databaseId": 9, "body": "Please explain this.",
                    "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:00:00Z",
                    "author": {"login": "maintainer"}}]}}}}}
            return []

        found = patch_messages.comments("token", job, api=api)
        self.assertEqual([(item["id"], item["surface"], item["channel"]) for item in found],
                         [(9, "pr", "pr")])

    def test_a_status_is_posted_only_once(self):
        calls = []

        def api(token, path, payload=None):
            calls.append((path, payload))
            return [] if payload is None else {}

        self.assertTrue(patch_messages.post_status(
            "token", self.repo, self.ghsa, "started", "Working.", api=api, state=self.state))
        self.assertTrue(patch_messages.post_status(
            "token", self.repo, self.ghsa, "started", "Working.", api=api, state=self.state,
            items=[]))
        posts = [call for call in calls if call[1] is not None]
        self.assertEqual(len(posts), 1)
        self.assertIn("<!-- t4p-status:started -->", posts[0][1]["body"])

    def test_a_marker_already_in_the_thread_is_not_posted_again(self):
        calls = []

        def api(token, path, payload=None):
            calls.append((path, payload))
            return {}

        items = [{"body": "hello <!-- t4p-status:started -->"}]
        self.assertTrue(patch_messages.post_status(
            "token", self.repo, self.ghsa, "started", "Working.", api=api, items=items))
        self.assertEqual(calls, [])

    def test_a_failed_post_is_retried_and_then_marked_sent(self):
        calls = []

        def failing(token, path, payload=None):
            calls.append((path, payload))
            raise urllib.error.HTTPError(path, 502, "Bad gateway", {}, None)

        def working(token, path, payload=None):
            calls.append((path, payload))
            return {}

        with self.assertRaises(urllib.error.HTTPError) as caught:
            patch_messages.post_status("token", self.repo, self.ghsa, "started", "Working.",
                                       api=failing, state=self.state, items=[])
        caught.exception.close()
        self.assertTrue(patch_messages.post_status(
            "token", self.repo, self.ghsa, "started", "Working.",
            api=working, state=self.state, items=[]))
        self.assertEqual(len([call for call in calls if call[1] is not None]), 2)
        self.assertTrue(patch_messages.post_status(
            "token", self.repo, self.ghsa, "started", "Working.",
            api=working, state=self.state, items=[]))
        self.assertEqual(len([call for call in calls if call[1] is not None]), 2)

    def test_a_reply_is_deduplicated_by_its_event(self):
        calls = []
        job = {"repo": self.repo, "ghsa": self.ghsa, "fork": {"name": "owner/project-ghsa"},
               "url": "https://github.com/owner/project-ghsa/pull/1"}

        def api(token, path, payload=None):
            calls.append((path, payload))
            return {}

        self.assertTrue(patch_messages.post_comment(
            "token", "pr", job, "Updated.", api=api, state=self.state, event="reply:pr:1"))
        self.assertTrue(patch_messages.post_comment(
            "token", "pr", job, "Updated.", api=api, state=self.state, event="reply:pr:1"))
        self.assertEqual(len([call for call in calls if call[1] is not None]), 1)

    def test_pr_replies_use_graphql_when_issues_are_disabled(self):
        calls = []
        job = {"repo": self.repo, "ghsa": self.ghsa,
               "fork": {"name": "owner/project-ghsa"},
               "url": "https://github.com/owner/project-ghsa/pull/1"}

        def api(token, path, payload=None):
            calls.append((path, payload))
            if path.startswith("/repos/owner/project-ghsa/issues/") and payload is not None:
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
            if path == "/repos/owner/project-ghsa/pulls/1":
                return {"node_id": "PR_node"}
            if path == "/graphql" and payload is not None:
                return {"data": {"addComment": {"commentEdge": {"node": {"id": "C_1"}}}}}
            return {}

        self.assertTrue(patch_messages.post_comment(
            "token", "pr", job, "Updated.", api=api, state=self.state, event="reply:pr:1"))
        self.assertTrue(any(path == "/graphql" for path, _ in calls))

    def test_pr_replies_use_a_review_when_graphql_comments_are_forbidden(self):
        calls = []
        job = {"repo": self.repo, "ghsa": self.ghsa,
               "fork": {"name": "owner/project-ghsa"},
               "url": "https://github.com/owner/project-ghsa/pull/1"}

        def api(token, path, payload=None):
            calls.append((path, payload))
            if path.startswith("/repos/owner/project-ghsa/issues/"):
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
            if path == "/repos/owner/project-ghsa/pulls/1":
                return {"node_id": "PR_node"}
            if path == "/graphql":
                return {"data": {"addComment": None},
                        "errors": [{"message": "This action is forbidden on workspace repositories."}]}
            if path == "/repos/owner/project-ghsa/pulls/1/reviews":
                return {"id": 1}
            return {}

        self.assertTrue(patch_messages.post_comment(
            "token", "pr", job, "Updated.", api=api, state=self.state, event="reply:pr:2"))
        self.assertTrue(any(path.endswith("/reviews") for path, _ in calls))

    def test_an_inline_review_comment_gets_a_threaded_reply(self):
        calls = []
        job = {"repo": self.repo, "ghsa": self.ghsa,
               "fork": {"name": "owner/project-ghsa"},
               "url": "https://github.com/owner/project-ghsa/pull/1"}

        def api(token, path, payload=None):
            calls.append((path, payload))
            return {}

        self.assertTrue(patch_messages.post_comment(
            "token", "pr", job, "Explained.", api=api, state=self.state,
            event="reply:pr:3", reply_to=4812048373))
        self.assertEqual(calls[0][0], "/repos/owner/project-ghsa/pulls/1/comments")
        self.assertEqual(calls[0][1]["in_reply_to"], 4812048373)

    def test_inline_review_comments_carry_their_thread_target(self):
        job = {"repo": self.repo, "ghsa": self.ghsa,
               "fork": {"name": "owner/project-ghsa"},
               "url": "https://github.com/owner/project-ghsa/pull/1"}

        def api(token, path, payload=None):
            if path.startswith("/repos/owner/project-ghsa/issues/"):
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
            if path.startswith("/repos/owner/project-ghsa/pulls/1/comments"):
                return [{"id": 7, "in_reply_to_id": 5, "body": "line note",
                         "path": "src/app.py", "line": 12,
                         "user": {"login": "maintainer"},
                         "created_at": "2026-01-01T00:00:00Z",
                         "updated_at": "2026-01-01T00:00:00Z"}]
            return []

        found = patch_messages.pull_request_comments("token", job, api=api)
        self.assertEqual(found[0]["channel"], "pr_review_comment")
        self.assertEqual(found[0]["reply_to"], 5)
        self.assertEqual(found[0]["path"], "src/app.py")

    def test_message_log_is_private_sqlite_state(self):
        calls = []

        def api(token, path, payload=None):
            calls.append((path, payload))
            return {}

        patch_messages.post_status("token", self.repo, self.ghsa, "started", "Working.",
                                   api=api, state=self.state, items=[])
        db = self.state / patch_messages.MESSAGE_DB
        self.assertTrue(db.is_file())
        self.assertEqual(db.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
