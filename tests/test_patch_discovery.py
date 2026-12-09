import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import patch_discovery


class PatchDiscoveryTest(unittest.TestCase):
    repo = "owner/project"
    ghsa = "GHSA-2345-6789-cfgh"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        (self.root / "config").mkdir()
        (self.root / "config/repos.txt").write_text(f"{self.repo}\n")
        work = self.root / "runs/owner-project"
        finding = work / "itemdb/findings/CONFIRMED/CC-01-example.md"
        finding.parent.mkdir(parents=True)
        (work / "meta.json").write_text(json.dumps({"repo": self.repo}))
        finding.write_text("---\nid: CC-01\ntitle: Example\nconfidence: CONFIRMED\nstatus: CONFIRMED\n---\n## Summary\nExample.\n")
        self.finding = finding
        with closing(sqlite3.connect(self.root / "state/findings.sqlite3")) as db, db:
            db.execute("CREATE TABLE submissions (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("INSERT INTO submissions VALUES (?, ?)",
                       (f"{self.repo}#CC-01", json.dumps({"status": "submitted", "ghsa_id": self.ghsa})))

    def run_discovery(self, prepare_result=(True, "", False), **options):
        with (patch.object(patch_discovery, "prepare", return_value=prepare_result) as prepare,
              patch.object(patch_discovery.github_rate, "snapshot", return_value={"resources": {}}),
              patch.object(patch_discovery.model_config, "patch_model", return_value="openrouter/author/model"),
              patch.object(patch_discovery.providers, "key", return_value="key"),
              patch.object(patch_discovery.remediate, "bot_login", return_value="tokens-4-patches"),
              patch.object(patch_discovery.remediate, "claim_credit") as claim,
              patch.object(patch_discovery.remediate, "start_job",
                           return_value={"status": "pull_request_opened"}) as start):
            result = patch_discovery.run_once(self.state, self.root, token="token", **options)
        return result, prepare, start, claim

    def run_prepare(self, advisory, request_fork=None, verified=True, **options):
        with (patch.object(patch_discovery.remediate, "advisory_ready", return_value=advisory),
              patch.object(patch_discovery.remediate, "verify_fork", return_value=verified),
              patch.object(patch_discovery.remediate, "request_fork",
                           side_effect=request_fork) as fork,
              patch.object(patch_discovery.github_rate, "snapshot", return_value={"resources": {}}),
              patch.object(patch_discovery.model_config, "patch_model", return_value="openrouter/author/model"),
              patch.object(patch_discovery.providers, "key", return_value="key"),
              patch.object(patch_discovery.remediate, "bot_login", return_value="tokens-4-patches"),
              patch.object(patch_discovery.remediate, "claim_credit"),
              patch.object(patch_discovery.remediate, "start_job",
                           return_value={"status": "pull_request_opened"}) as start):
            result = patch_discovery.run_once(self.state, self.root, token="token", **options)
        return result, fork, start

    def test_a_submitted_advisory_in_the_pool_is_started(self):
        result, prepare, start, _claim = self.run_discovery()
        self.assertEqual(result, [{"repo": self.repo, "ghsa": self.ghsa, "status": "started",
                                   "result": "pull_request_opened"}])
        self.assertEqual(prepare.call_args.args, ("token", self.repo, self.ghsa))
        self.assertTrue(prepare.call_args.kwargs["create_fork"])
        self.assertTrue(start.call_args.args[-1])

    def test_a_finding_reclassified_as_rejected_does_not_start_a_job(self):
        rejected = self.finding.parent.parent / "REJECTED"
        rejected.mkdir()
        self.finding.write_text("---\nid: CC-01\ntitle: Example\nconfidence: CONFIRMED\nstatus: REJECTED\n---\n## Summary\nExample.\n")
        self.finding.rename(rejected / self.finding.name)
        result, prepare, start, _claim = self.run_discovery()
        self.assertEqual(result, [])
        prepare.assert_not_called()
        start.assert_not_called()

    def test_a_removed_target_is_not_started(self):
        (self.root / "config/repos.txt").write_text("")
        result, prepare, start, _claim = self.run_discovery()
        self.assertEqual(result, [])
        prepare.assert_not_called()
        start.assert_not_called()

    def test_a_missing_target_list_is_an_error(self):
        (self.root / "config/repos.txt").unlink()
        with self.assertRaisesRegex(ValueError, "T4P_DATA_ROOT"):
            patch_discovery.run_once(self.state, self.root, token="token")

    def test_an_existing_job_is_left_alone(self):
        directory = patch_discovery.job_directory(self.state, self.repo, self.ghsa)
        directory.mkdir()
        (directory / "job.json").write_text(json.dumps({"status": "pull_request_opened"}))
        result, prepare, start, _claim = self.run_discovery()
        self.assertEqual(result, [])
        prepare.assert_not_called()
        start.assert_not_called()

    def test_an_earlier_wait_for_the_fork_is_retried(self):
        directory = patch_discovery.job_directory(self.state, self.repo, self.ghsa)
        directory.mkdir()
        (directory / "job.json").write_text(json.dumps({
            "status": "needs_review", "step": patch_discovery.WAITING_FOR_FORK}))
        result, _prepare, start, _claim = self.run_discovery()
        self.assertEqual(result[0]["status"], "started")
        start.assert_called_once()

    def test_a_retry_request_starts_even_when_the_job_was_just_checked(self):
        directory = patch_discovery.job_directory(self.state, self.repo, self.ghsa)
        directory.mkdir()
        (directory / "job.json").write_text(json.dumps({
            "status": "retry_requested",
            "step": "Waiting for the patch worker to retry."}))
        key = f"{self.repo.casefold()}#{self.ghsa}"
        (self.state / "patch-discovery.json").write_text(json.dumps({key: time.time()}))
        result, _prepare, start, _claim = self.run_discovery()
        self.assertEqual(result[0]["status"], "started")
        start.assert_called_once()

    def test_an_ineligible_advisory_is_not_started(self):
        with (patch.object(patch_discovery, "prepare", return_value=(False, "not yet", False)) as prepare,
              patch.object(patch_discovery.github_rate, "snapshot", return_value={"resources": {}}),
              patch.object(patch_discovery.remediate, "bot_login", return_value="tokens-4-patches"),
              patch.object(patch_discovery.remediate, "claim_credit"),
              patch.object(patch_discovery.remediate, "start_job") as start):
            result = patch_discovery.run_once(self.state, self.root, token="token")
        self.assertEqual(result[0]["status"], "waiting")
        prepare.assert_called_once()
        start.assert_not_called()

    def test_watching_an_advisory_claims_the_worker_credit(self):
        result, _prepare, _start, claim = self.run_discovery()
        self.assertEqual(result[0]["status"], "started")
        claim.assert_called_once_with("token", self.repo, self.ghsa, "tokens-4-patches")
        saved = json.loads((self.state / "patch-credit.json").read_text())
        self.assertIn(f"{self.repo}#{self.ghsa}", saved)
        # A later run inside the retry window does not call GitHub again.
        _result, _prepare, _start, claim = self.run_discovery()
        claim.assert_not_called()

    def test_dry_run_does_not_claim_credit(self):
        _result, _prepare, _start, claim = self.run_discovery(dry_run=True)
        claim.assert_not_called()
        self.assertFalse((self.state / "patch-credit.json").exists())

    def test_a_low_rate_limit_defers_discovery(self):
        with (patch.object(patch_discovery.github_rate, "snapshot",
                           return_value={"resources": {"core": {"remaining": 10}}}),
              patch.object(patch_discovery, "prepare") as prepare,
              patch.object(patch_discovery.remediate, "start_job") as start):
            result = patch_discovery.run_once(self.state, self.root, token="token")
        self.assertEqual(result[0]["status"], "deferred")
        prepare.assert_not_called()
        start.assert_not_called()

    def test_dry_run_does_not_start_work(self):
        result, prepare, start, _claim = self.run_discovery(dry_run=True)
        self.assertEqual(result[0]["status"], "would_start")
        self.assertFalse(prepare.call_args.kwargs["create_fork"])
        start.assert_not_called()
        self.assertFalse((self.state / "patch-discovery.json").exists())

    def test_an_accepted_advisory_without_a_fork_creates_it_and_waits(self):
        result, fork, start = self.run_prepare(({}, None))
        self.assertEqual(result[0]["status"], "creating_fork")
        fork.assert_called_once_with("token", self.repo, self.ghsa)
        start.assert_not_called()
        saved = json.loads((self.state / "patch-forks.json").read_text())
        self.assertIn(f"{self.repo}#{self.ghsa}", saved)

    def test_a_recent_fork_request_is_not_repeated(self):
        # The next poll is due quickly, but the request itself waits much longer.
        with (patch.object(patch_discovery.time, "time", side_effect=[1000.0, 1120.0]),
              patch.object(patch_discovery.remediate, "advisory_ready", return_value=({}, None)),
              patch.object(patch_discovery.remediate, "request_fork") as fork,
              patch.object(patch_discovery.github_rate, "snapshot", return_value={"resources": {}}),
              patch.object(patch_discovery.remediate, "bot_login", return_value="tokens-4-patches"),
              patch.object(patch_discovery.remediate, "claim_credit"),
              patch.object(patch_discovery.remediate, "start_job") as start):
            first = patch_discovery.run_once(self.state, self.root, token="token")
            second = patch_discovery.run_once(self.state, self.root, token="token")
        self.assertEqual([item["status"] for item in first + second], ["creating_fork", "creating_fork"])
        fork.assert_called_once()
        start.assert_not_called()

    def test_a_started_fork_lets_the_job_run(self):
        result, fork, start = self.run_prepare(
            ({}, {"name": f"{self.repo}-ghsa-2345-6789-cfgh", "id": 42}))
        self.assertEqual(result[0]["status"], "started")
        fork.assert_not_called()
        start.assert_called_once()

    def test_a_fork_listed_before_its_repository_is_ready_waits(self):
        result, fork, start = self.run_prepare(
            ({}, {"name": f"{self.repo}-ghsa-2345-6789-cfgh", "id": 42}), verified=False)
        self.assertEqual(result[0]["status"], "creating_fork")
        fork.assert_not_called()
        start.assert_not_called()

    def test_dry_run_does_not_create_a_fork(self):
        result, fork, start = self.run_prepare(({}, None), dry_run=True)
        self.assertEqual(result[0]["status"], "waiting")
        fork.assert_not_called()
        start.assert_not_called()
        self.assertFalse((self.state / "patch-forks.json").exists())

    def test_a_rejected_fork_request_is_reported_and_retried_later(self):
        error = HTTPError("https://api.github.com", 403, "Forbidden", {}, None)
        result, fork, start = self.run_prepare(({}, None), request_fork=error)
        self.assertEqual(result[0]["status"], "waiting")
        self.assertIn("403", result[0]["reason"])
        start.assert_not_called()
        self.assertTrue((self.state / "patch-forks.json").is_file())

    def test_the_limit_counts_started_jobs(self):
        second = "owner/other"
        (self.root / "config/repos.txt").write_text(f"{self.repo}\n{second}\n")
        with closing(sqlite3.connect(self.root / "state/findings.sqlite3")) as db, db:
            db.execute("INSERT INTO submissions VALUES (?, ?)",
                       (f"{second}#CC-02", json.dumps({"status": "submitted", "ghsa_id": "GHSA-2222-3333-cccc"})))
        work = self.root / "runs/owner-other"
        finding = work / "itemdb/findings/CONFIRMED/CC-02-example.md"
        finding.parent.mkdir(parents=True)
        (work / "meta.json").write_text(json.dumps({"repo": second}))
        finding.write_text("---\nid: CC-02\ntitle: Other\nconfidence: CONFIRMED\nstatus: CONFIRMED\n---\n## Summary\nOther.\n")
        result, _prepare, start, _claim = self.run_discovery(limit=1)
        self.assertEqual(len(result), 1)
        self.assertEqual(start.call_count, 1)


if __name__ == "__main__":
    unittest.main()
