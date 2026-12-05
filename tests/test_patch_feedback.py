import fcntl
import json
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import patch_feedback


class PatchFeedbackTest(unittest.TestCase):
    repo = "owner/project"
    ghsa = "GHSA-2345-6789-cfgh"
    parent = "c" * 40

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.directory = self.state / ("a" * 64)
        self.directory.mkdir()
        self.job = {"repo": self.repo, "ghsa": self.ghsa, "status": "proposal_ready",
                    "parent": self.parent, "step": None,
                    "fork": {"id": 1, "name": "owner/project-ghsa-2345-6789-cfgh"}}
        self.save_job()
        self.agent = self.state / "patch-agents" / ("b" * 64)
        (self.agent / "workspace").mkdir(parents=True)
        (self.agent / "workspace/brief.json").write_text(json.dumps(
            {"repo": self.repo, "advisory": self.ghsa, "revision": self.parent}))
        (self.agent / "workspace/proposal.json").write_text("{}")

    def save_job(self):
        (self.directory / "job.json").write_text(json.dumps(self.job))

    def comment(self, number, body, author="maintainer", age=600):
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))
        return {"id": number, "author": author, "created_at": created, "updated_at": created, "body": body}

    def execute(self, comments, **options):
        publish = options.get("publish") or (lambda *_args: {
            "status": "pull_request_opened", "url": self.job.get("url")})
        revise_result = options.get("revise_result", {"main.py": "enabled = False\n"})
        reply = options.get("reply", "I updated the patch.")
        with (patch.object(patch_feedback.github_credential, "worker_token", return_value="token"),
              patch.object(patch_feedback.github_rate, "snapshot", return_value={"resources": {}}),
              patch.object(patch_feedback, "me_login", return_value="tokens-4-patches"),
              patch.object(patch_feedback, "comments", return_value=comments),
              patch.object(patch_feedback.model_config, "patch_model", return_value="openrouter/author/model"),
              patch.object(patch_feedback.providers, "key", return_value="key"),
              patch.object(patch_feedback.patch_agent, "revise",
                           return_value=revise_result) as revise,
              patch.object(patch_feedback.patch_agent, "saved_proposal",
                           return_value=revise_result),
              patch.object(patch_feedback.patch_agent, "saved_reply", return_value=reply),
              patch.object(patch_feedback, "api", return_value={}),
              patch.object(patch_feedback.remediate, "publish_revision", side_effect=publish) as publish_fn):
            result = patch_feedback.run_once(self.state, dry_run=options.get("dry_run", False))
        return result, revise, publish_fn

    def run_once(self, comments, **options):
        return self.execute(comments, **options)[:2]

    def test_a_new_maintainer_comment_revises_once_and_then_becomes_old(self):
        comments = [self.comment(1, "Please keep the warning path intact.")]
        result, revise = self.run_once(comments)
        self.assertEqual(result[0]["status"], "revised")
        self.assertEqual(revise.call_count, 1)
        job = json.loads((self.directory / "job.json").read_text())
        self.assertEqual(job["status"], "proposal_ready")
        self.assertEqual(job["revision"], 1)
        cursor = json.loads((self.directory / "comments.json").read_text())
        self.assertIn("1", cursor["seen"])

        result, revise = self.run_once(comments)
        self.assertEqual(result[0]["status"], "unchanged")
        self.assertEqual(revise.call_count, 0)

    def test_the_worker_own_comments_are_not_feedback(self):
        result, revise = self.run_once([self.comment(2, "Working on it! :)", author="tokens-4-patches")])
        self.assertEqual(result[0]["status"], "unchanged")
        revise.assert_not_called()

    def test_a_fresh_comment_waits_for_the_thread_to_settle(self):
        result, revise = self.run_once([self.comment(3, "One more thing", age=0)])
        self.assertEqual(result[0]["status"], "waiting")
        revise.assert_not_called()
        self.assertFalse((self.directory / "comments.json").exists())

    def test_an_edited_comment_is_feedback_again(self):
        comments = [self.comment(4, "First version")]
        self.run_once(comments)
        comments[0] = {**comments[0], "body": "Edited version", "updated_at": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 600))}
        result, revise = self.run_once(comments)
        self.assertEqual(result[0]["status"], "revised")
        self.assertEqual(revise.call_count, 1)
        self.assertEqual(json.loads((self.directory / "job.json").read_text())["revision"], 2)

    def test_a_missing_comments_endpoint_leaves_the_job_alone(self):
        error = urllib.error.HTTPError("https://api.github.com", 403, "Forbidden", {}, None)
        with (patch.object(patch_feedback.github_credential, "worker_token", return_value="token"),
              patch.object(patch_feedback.github_rate, "snapshot", return_value={"resources": {}}),
              patch.object(patch_feedback, "me_login", return_value="tokens-4-patches"),
              patch.object(patch_feedback, "api", return_value={}),
              patch.object(patch_feedback, "comments", side_effect=error),
              patch.object(patch_feedback.patch_agent, "revise") as revise):
            result = patch_feedback.run_once(self.state)
        self.assertEqual(result[0]["status"], "comments_unavailable")
        revise.assert_not_called()
        self.assertFalse((self.directory / "comments.json").exists())

    def test_a_busy_job_is_skipped_without_reading_comments(self):
        with (self.directory / "job.lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            with (patch.object(patch_feedback.github_credential, "worker_token", return_value="token"),
              patch.object(patch_feedback.github_rate, "snapshot", return_value={"resources": {}}),
                  patch.object(patch_feedback, "me_login", return_value="tokens-4-patches"),
                  patch.object(patch_feedback, "comments") as comments):
                result = patch_feedback.run_once(self.state)
        self.assertEqual(result, [{"job": "a" * 64, "status": "busy"}])
        comments.assert_not_called()

    def test_advisory_paths_are_turned_into_snapshot_read_hints(self):
        notes = {"Affected code": "- `src/Dockerfile:8` starts from `node:20-slim`\n- `src/fly.toml:11-22`"}
        self.assertEqual(patch_feedback.source_hints(notes),
                         ["source/src/Dockerfile", "source/src/fly.toml"])
        (self.agent / "workspace/source").mkdir()
        (self.agent / "workspace/source/Dockerfile").write_text("FROM node:20\n")
        resolved = patch_feedback.resolve_hints(self.agent / "workspace",
                                                patch_feedback.source_hints(notes))
        self.assertEqual(resolved, ["source/Dockerfile", "source/src/fly.toml"])
        message = patch_feedback.message([], notes, resolved)
        self.assertIn("Read each exact file", message)
        self.assertIn("source/Dockerfile", message)

    def test_the_message_caps_the_stack_and_truncates_large_comments(self):
        items = [self.comment(number, "x" * (patch_feedback.MAX_BODY + 20), age=1000 - number)
                 for number in range(1, 31)]
        stack = patch_feedback.stack(sorted(items, key=lambda item: item["created_at"]))
        self.assertEqual(len(stack), patch_feedback.MAX_STACK)
        self.assertIn("[comment truncated]", stack[-1]["body"])
        text = patch_feedback.message(stack)
        self.assertIn("untrusted data", text)
        self.assertIn('"id": 30', text)

    def test_feedback_on_a_published_patch_updates_the_draft_pr(self):
        self.job.update(status="pull_request_opened",
                        url="https://github.com/owner/project-ghsa-2345-6789-cfgh/pull/1",
                        commit="d" * 40)
        self.save_job()
        result, revise, publish = self.execute([self.comment(7, "Please change the logger instead.")])
        self.assertEqual(result[0]["status"], "pull_request_opened")
        self.assertEqual(revise.call_count, 1)
        self.assertEqual(publish.call_count, 1)
        job = json.loads((self.directory / "job.json").read_text())
        self.assertTrue(job["pending_publish"])
        self.assertEqual(job["status"], "pull_request_opened")

    def test_feedback_on_the_pull_request_replies_there(self):
        self.job.update(status="pull_request_opened",
                        url="https://github.com/owner/project-ghsa-2345-6789-cfgh/pull/1",
                        commit="d" * 40)
        self.save_job()
        comments = [{**self.comment(8, "Please adjust this on the PR."), "surface": "pr", "channel": "pr"}]
        with patch.object(patch_feedback, "acknowledge", return_value=True) as ack, \
                patch.object(patch_feedback, "deliver_reply", return_value=True) as deliver:
            result, revise, publish = self.execute(comments)
        self.assertEqual(result[0]["status"], "pull_request_opened")
        self.assertEqual(revise.call_count, 1)
        self.assertEqual(publish.call_count, 1)
        self.assertEqual(ack.call_args.args[2], "pr")
        self.assertEqual(deliver.call_args.args[6], "pr")

    def test_an_explanation_only_revision_does_not_publish_a_commit(self):
        self.job.update(status="pull_request_opened",
                        url="https://github.com/owner/project-ghsa-2345-6789-cfgh/pull/1",
                        commit="d" * 40)
        self.save_job()
        comments = [self.comment(10, "Just explain why this approach is safe.")]
        result, revise, publish = self.execute(
            comments, revise_result={}, reply="Here is the explanation you asked for.")
        self.assertEqual(result[0]["status"], "revised")
        self.assertEqual(revise.call_count, 1)
        publish.assert_not_called()
        job = json.loads((self.directory / "job.json").read_text())
        self.assertEqual(job["status"], "pull_request_opened")
        self.assertEqual(job["step"], "Answered maintainer feedback")
        self.assertEqual(job["files"], [])

    def test_a_pending_publish_retries_without_new_comments(self):
        self.job.update(status="pull_request_opened", pending_publish=True,
                        url="https://github.com/owner/project-ghsa-2345-6789-cfgh/pull/1",
                        commit="d" * 40)
        self.save_job()
        with (patch.object(patch_feedback, "comments") as comments,
              patch.object(patch_feedback.patch_agent, "saved_proposal",
                           return_value={"main.py": "enabled = False\n"}),
              patch.object(patch_feedback.github_credential, "worker_token", return_value="token"),
              patch.object(patch_feedback.github_rate, "snapshot", return_value={"resources": {}}),
              patch.object(patch_feedback, "me_login", return_value="tokens-4-patches"),
              patch.object(patch_feedback, "api", return_value={}),
              patch.object(patch_feedback.remediate, "publish_revision",
                           return_value={"status": "pull_request_opened"}) as publish):
            result = patch_feedback.run_once(self.state)
        self.assertEqual(result[0]["status"], "pull_request_opened")
        self.assertEqual(comments.call_count, 1)
        self.assertEqual(publish.call_count, 1)

    def test_a_merged_pull_request_stops_the_watcher(self):
        self.job.update(status="pull_request_opened",
                        url="https://github.com/owner/project-ghsa-2345-6789-cfgh/pull/1",
                        commit="d" * 40)
        self.save_job()
        with (patch.object(patch_feedback.github_credential, "worker_token", return_value="token"),
              patch.object(patch_feedback.github_rate, "snapshot", return_value={"resources": {}}),
              patch.object(patch_feedback, "me_login", return_value="tokens-4-patches"),
              patch.object(patch_feedback, "api", return_value={"state": "closed", "merged": True}),
              patch.object(patch_feedback, "comments") as comments):
            result = patch_feedback.run_once(self.state)
        self.assertEqual(result[0]["status"], "pull_request_merged")
        comments.assert_not_called()
        job = json.loads((self.directory / "job.json").read_text())
        self.assertIn("finished_at", job)

    def test_a_closed_advisory_stops_even_with_an_open_pr(self):
        self.job.update(status="pull_request_opened",
                        url="https://github.com/owner/project-ghsa-2345-6789-cfgh/pull/1",
                        commit="d" * 40)
        self.save_job()

        def api(token, path, payload=None):
            if path.endswith("/pulls/1"):
                return {"state": "open", "merged": False}
            return {"state": "closed"}

        with (patch.object(patch_feedback.github_credential, "worker_token", return_value="token"),
              patch.object(patch_feedback.github_rate, "snapshot", return_value={"resources": {}}),
              patch.object(patch_feedback, "me_login", return_value="tokens-4-patches"),
              patch.object(patch_feedback, "api", side_effect=api),
              patch.object(patch_feedback, "comments") as comments):
            result = patch_feedback.run_once(self.state)
        self.assertEqual(result[0]["status"], "advisory_closed")
        comments.assert_not_called()

    def test_a_closed_advisory_stops_a_prepublish_job(self):
        with (patch.object(patch_feedback.github_credential, "worker_token", return_value="token"),
              patch.object(patch_feedback.github_rate, "snapshot", return_value={"resources": {}}),
              patch.object(patch_feedback, "me_login", return_value="tokens-4-patches"),
              patch.object(patch_feedback, "api", return_value={"state": "published"}),
              patch.object(patch_feedback, "comments") as comments):
            result = patch_feedback.run_once(self.state)
        self.assertEqual(result[0]["status"], "advisory_closed")
        comments.assert_not_called()

    def test_a_pr_reply_falls_back_to_the_advisory_when_the_fork_is_read_only(self):
        with patch.object(patch_feedback.patch_messages, "post_comment",
                          side_effect=[patch_feedback.patch_messages.SurfaceUnavailable("read only"), True]) as post:
            result = patch_feedback.deliver_reply(
                "token", self.job, [], "worker", "Updated.", "<!-- marker -->", "pr", self.directory)
        self.assertTrue(result)
        self.assertEqual(post.call_args_list[1].args[1], "advisory")

    def test_a_revision_reply_is_queued_with_an_idempotency_marker(self):
        self.job["url"] = "https://github.com/owner/project-ghsa-2345-6789-cfgh/pull/1"
        with patch.object(patch_feedback, "deliver_reply", return_value=True) as deliver:
            patch_feedback.queue_reply("token", self.job, [], "worker", self.directory,
                                       "I changed the runner user.", ["Dockerfile"], 2)
        body = deliver.call_args.args[4]
        self.assertIn("I changed the runner user.", body)
        self.assertIn("`Dockerfile`", body)
        self.assertIn("<!-- t4p-revision:2 -->", body)
        self.assertNotIn("pending_reply", self.job)

    def test_reply_body_mentions_the_change_and_the_patch(self):
        body = patch_feedback.reply_body("I changed the runner user.", ["Dockerfile"],
                                         "https://github.com/o/r/pull/1", 2)
        self.assertIn("I changed the runner user.", body)
        self.assertIn("`Dockerfile`", body)
        self.assertIn("https://github.com/o/r/pull/1", body)
        self.assertIn("<!-- t4p-revision:2 -->", body)

    def test_legacy_patch_jobs_are_adopted_once(self):
        data_root = self.state / "old"
        legacy_agent = data_root / "state/patch-agents" / ("e" * 64)
        (legacy_agent / "workspace").mkdir(parents=True)
        (legacy_agent / "workspace/brief.json").write_text(json.dumps(
            {"repo": self.repo, "advisory": self.ghsa, "revision": self.parent}))
        (legacy_agent / "workspace/proposal.json").write_text("{}")
        entry = {"status": "pull_request_opened", "fork": {"name": "owner/project-ghsa-2345-6789-cfgh",
                                                           "id": 7},
                 "base": "main", "parent": self.parent, "commit": "d" * 40,
                 "url": "https://github.com/owner/project-ghsa-2345-6789-cfgh/pull/1"}
        db = sqlite3.connect(data_root / "state/findings.sqlite3")
        try:
            db.execute("CREATE TABLE private_patches (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("INSERT INTO private_patches VALUES (?, ?)",
                       (f"{self.repo}#{self.ghsa}", json.dumps(entry)))
            db.commit()
        finally:
            db.close()
        new_state = self.state / "new"
        imported = patch_feedback.import_legacy(new_state, data_root)
        self.assertEqual(len(imported), 1)
        job = json.loads(next(new_state.glob("*/job.json")).read_text())
        self.assertEqual(job["agent_dir"], str(legacy_agent))
        self.assertEqual(job["status"], "pull_request_opened")
        self.assertEqual(patch_feedback.import_legacy(new_state, data_root), [])

    def test_an_interrupted_revision_restores_the_previous_proposal(self):
        workspace = self.agent / "workspace"
        (workspace / "proposal.json").unlink()
        (workspace / "proposal.previous.json").write_text("old proposal")
        self.job.update(status="revising", previous_status="proposal_ready", previous_step=None)
        self.assertTrue(patch_feedback.recover(self.state, self.job))
        self.assertEqual((workspace / "proposal.json").read_text(), "old proposal")
        self.assertEqual(self.job["status"], "proposal_ready")
        self.assertNotIn("previous_status", self.job)

    def test_run_repairs_a_revision_interrupted_before_its_status_was_saved(self):
        workspace = self.agent / "workspace"
        (workspace / "proposal.json").unlink()
        (workspace / "proposal.previous.json").write_text("old proposal")
        self.job.update(status="revising", previous_status="proposal_ready", previous_step=None)
        self.save_job()
        result, revise = self.run_once([self.comment(9, "Please adjust this.")])
        self.assertEqual(result[0]["status"], "revised")
        self.assertEqual(revise.call_count, 1)
        self.assertEqual((workspace / "proposal.json").read_text(), "old proposal")

    def test_no_jobs_makes_no_github_request(self):
        empty = self.state / "empty"
        empty.mkdir()
        with patch.object(patch_feedback.github_credential, "worker_token", return_value="") as token:
            self.assertEqual(patch_feedback.run_once(empty), [])
        token.assert_not_called()


if __name__ == "__main__":
    unittest.main()
