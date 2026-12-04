import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import patch_agent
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
