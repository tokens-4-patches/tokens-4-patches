import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import patch_agent
import providers
import remediate


class RemediationTest(unittest.TestCase):
    repo = "owner/project"
    ghsa = "GHSA-2345-6789-cfgh"
    fork = "owner/project-ghsa-2345-6789-cfgh"

    def test_commit_preserves_the_base_tree_outside_the_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "source"
            directory.mkdir()
            patch_agent.git(directory, "init", "--quiet")
            (directory / "first.py").write_text("enabled = True\n")
            (directory / "other.py").write_text("name = 'unrelated'\n")
            patch_agent.git(directory, "add", ".")
            patch_agent.git(directory, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base")
            parent = patch_agent.git(directory, "rev-parse", "HEAD").decode().strip()
            objects = Path(tmp) / "objects"
            patch_agent.git(directory, "clone", "--quiet", "--bare", str(directory), str(objects))
            commit = remediate.create_commit(objects, parent, {"first.py": "enabled = False\n"})
            self.assertEqual(patch_agent.git(objects, "rev-parse", f"{commit}^").decode().strip(), parent)
            self.assertEqual(patch_agent.git(objects, "diff", "--name-only", parent, commit).decode().strip(), "first.py")
            self.assertEqual(patch_agent.git(objects, "show", f"{commit}:first.py"), b"enabled = False\n")

    def test_unaccepted_report_never_reaches_the_model(self):
        response = {"ghsa_id": self.ghsa, "state": "draft", "submission": {"accepted": False}}
        with (patch.object(remediate, "github", return_value=response),
              patch.object(patch_agent, "propose") as propose):
            with self.assertRaises(patch_agent.NeedsReview):
                remediate.run(Path("."), {}, lambda *args: None, "token", "key", "model", self.repo, self.ghsa, True)
        propose.assert_not_called()

    def test_an_accepted_report_without_a_fork_can_be_started(self):
        response = {"ghsa_id": self.ghsa, "state": "draft", "submission": {"accepted": True},
                    "private_fork": None}
        with patch.object(remediate, "github", return_value=response):
            _data, fork = remediate.advisory_ready("token", self.repo, self.ghsa)
            self.assertIsNone(fork)
            with self.assertRaisesRegex(patch_agent.NeedsReview, "temporary private fork"):
                remediate.advisory("token", self.repo, self.ghsa)

    def test_creating_the_temporary_private_fork_uses_the_advisory_fork_endpoint(self):
        calls = []

        def fake_github(token, repo, endpoint, payload=None, method=None):
            calls.append((repo, endpoint, payload, method))
            return {}

        with patch.object(remediate, "github", side_effect=fake_github):
            remediate.request_fork("token", self.repo, self.ghsa)
        self.assertEqual(calls, [(self.repo, f"/security-advisories/{self.ghsa}/forks", None, "POST")])

    def test_verifying_the_fork_checks_the_repository_metadata(self):
        fork = {"name": self.fork, "id": 42}
        for metadata, expected in (({"id": 42, "private": True}, True),
                                   ({"id": 7, "private": True}, False),
                                   ({"id": 42, "private": False}, False),
                                   ([], False)):
            with self.subTest(metadata=metadata), patch.object(remediate, "github", return_value=metadata):
                self.assertIs(remediate.verify_fork("token", fork), expected)

    def test_lost_pr_response_is_reconciled_without_duplicate_writes(self):
        parent, commit = "a" * 40, "b" * 40
        advisory = {"ghsa_id": self.ghsa, "state": "draft", "submission": {"accepted": True},
                    "private_fork": {"id": 42, "full_name": self.fork, "private": True},
                    "description": "## Remediation idea\nChoose a safe default."}
        metadata = {"id": 42, "private": True, "default_branch": "main"}
        branch_head = None
        pulls = []
        job = {}

        def fake_github(token, repo, endpoint, payload=None):
            if repo == self.repo:
                self.assertEqual(endpoint, f"/security-advisories/{self.ghsa}")
                self.assertIsNone(payload)
                return advisory
            self.assertEqual(repo, self.fork)
            if endpoint == "":
                return metadata
            if endpoint.startswith("/pulls?"):
                return pulls
            if endpoint == "/pulls":
                self.assertTrue(payload["draft"])
                pulls.append({"number": 5})
                raise TimeoutError("response lost")
            self.fail(f"Unexpected GitHub request: {endpoint}")

        def fake_branch(token, repo, branch, **kwargs):
            self.assertEqual(repo, self.fork)
            return parent if branch == "main" else branch_head

        def fake_git(directory, *args, token=None):
            nonlocal branch_head
            self.assertEqual(job.get("commit"), commit)
            self.assertEqual(args[0], "push")
            self.assertEqual(args[2], f"https://github.com/{self.fork}.git")
            self.assertTrue(args[1].endswith(":"))
            branch_head = commit

        def save(status, step):
            job.update(status=status, step=step)

        with (patch.object(remediate, "github", side_effect=fake_github),
              patch.object(remediate, "branch_sha", side_effect=fake_branch),
              patch.object(remediate, "create_commit", return_value=commit),
              patch.object(patch_agent, "fetch_revision"),
              patch.object(patch_agent, "git", side_effect=fake_git) as git,
              patch.object(patch_agent, "propose", return_value={"first.py": "enabled = False\n"}) as propose):
            with self.assertRaises(TimeoutError):
                remediate.run(Path("."), job, save, "token", "key", "model", self.repo, self.ghsa, True)
            result = remediate.run(Path("."), job, save, "token", "", "model", self.repo, self.ghsa, True)
        self.assertEqual(result["url"], f"https://github.com/{self.fork}/pull/5")
        git.assert_called_once()
        propose.assert_called_once()

    def test_claiming_credit_preserves_existing_credits_and_skips_duplicates(self):
        calls = []

        def fake_github(token, repo, endpoint, payload=None, method=None):
            calls.append((endpoint, payload, method))
            if payload is None:
                return {"state": "draft", "credits": [{"login": "octocat", "type": "finder"}]}
            return {}

        with patch.object(remediate, "github", side_effect=fake_github):
            self.assertTrue(remediate.claim_credit("token", self.repo, self.ghsa, "tokens-4-patches"))
        self.assertEqual(calls[-1], (f"/security-advisories/{self.ghsa}", {"credits": [
            {"login": "octocat", "type": "finder"},
            {"login": "tokens-4-patches", "type": "reporter"}]}, "PATCH"))

        calls.clear()

        def already_credited(token, repo, endpoint, payload=None, method=None):
            calls.append((endpoint, payload, method))
            return {"state": "draft", "credits": [{"login": "Tokens-4-Patches", "type": "reporter"}]}

        with patch.object(remediate, "github", side_effect=already_credited):
            self.assertFalse(remediate.claim_credit("token", self.repo, self.ghsa, "tokens-4-patches"))
        self.assertEqual(len(calls), 1)

        calls.clear()
        with patch.object(remediate, "github", return_value={"state": "closed", "credits": []}):
            self.assertFalse(remediate.claim_credit("token", self.repo, self.ghsa, "tokens-4-patches"))

    def test_a_missing_key_names_the_provider_of_the_model(self):
        advisory = {"ghsa_id": self.ghsa, "state": "draft", "submission": {"accepted": True},
                    "private_fork": {"id": 42, "full_name": self.fork, "private": True}}
        metadata = {"id": 42, "private": True, "default_branch": "main"}

        def fake_github(token, repo, endpoint, payload=None):
            return advisory if repo == self.repo else metadata if endpoint == "" else []

        for model, name in (("vendor/x", "OPENROUTER_API_KEY"), ("zai-coding-plan/glm-5.4", "ZAI_API_KEY")):
            with (self.subTest(model=model),
                  patch.object(remediate, "github", side_effect=fake_github),
                  patch.object(remediate, "branch_sha", side_effect=lambda token, repo, branch, **options: "a" * 40 if branch == "main" else None),
                  patch.object(patch_agent, "propose") as propose):
                with self.assertRaisesRegex(patch_agent.NeedsReview, f"Set {name} to generate the patch proposal."):
                    remediate.run(Path("."), {}, lambda *args: None, "token", "", model, self.repo, self.ghsa, True)
            propose.assert_not_called()
        # A model that cannot be read falls back to the provider of the built-in model.
        self.assertIs(remediate.model_provider("not a model"), providers.PROVIDERS["openrouter"])
        self.assertIs(remediate.model_provider("openrouter/auto"), providers.PROVIDERS["openrouter"])
        self.assertIs(remediate.model_provider("zai-coding-plan/glm-5.4"), providers.PROVIDERS["zai-coding-plan"])

    def test_status_updates_use_the_unscoped_github_api(self):
        captured = {}

        def post_status(token, repo, ghsa, event, text, *, api=None, **options):
            captured["api"] = api or remediate.github_rate.api_json

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(remediate.patch_messages, "post_status", side_effect=post_status):
            remediate.notify_status("token", Path(tmp), {"repo": self.repo, "ghsa": self.ghsa},
                                    "started", "Working.")
        self.assertIs(captured["api"], remediate.github_rate.api_json)

    def test_the_worker_passes_the_key_of_the_models_provider(self):
        built_in = "openrouter/deepseek/deepseek-v4.1-flash-1017"
        cases = (([], {"OPENROUTER_API_KEY": "router-secret"}, built_in, "router-secret"),
                 (["--model", "zai-coding-plan/glm-5.4"], {"ZAI_API_KEY": "zai-secret", "OPENROUTER_API_KEY": "router-secret"},
                  "zai-coding-plan/glm-5.4", "zai-secret"),
                 # OpenCode's own name for the Z.AI key is accepted too.
                 (["--model", "zai-coding-plan/glm-5.4"], {"ZHIPU_API_KEY": "zhipu-secret"}, "zai-coding-plan/glm-5.4", "zhipu-secret"))
        for option, keys, model, key in cases:
            with self.subTest(option=option, keys=keys), tempfile.TemporaryDirectory() as tmp, \
                    patch.dict("os.environ", {"XDG_CONFIG_HOME": tmp, "OPENROUTER_MODEL": "", "ZAI_API_KEY": "", "ZHIPU_API_KEY": "",
                                              "OPENROUTER_API_KEY": "", **keys}), \
                    patch.object(remediate.github_credential, "worker_token", return_value="token"), \
                    patch.object(remediate, "notify_status"), \
                    patch.object(remediate, "run", return_value={"status": "proposal_ready", "files": []}) as run, \
                    patch("sys.argv", ["remediate.py", self.repo, self.ghsa, "--state", tmp, *option]), \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(remediate.main(), 0)
            self.assertEqual(run.call_args.args[3:6], ("token", key, model))
