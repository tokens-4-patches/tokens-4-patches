import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import patch_agent


class PatchAgentTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.job = Path(tmp.name)
        self.workspace = self.job / "workspace"
        self.workspace.mkdir()
        self.events = self.job / "events.jsonl"

    def test_snapshot_uses_pinned_blobs_and_skips_build_outputs_and_symlinks(self):
        repo = self.job / "repo"
        repo.mkdir()
        patch_agent.git(repo, "init", "--quiet")
        (repo / "main.py").write_text("enabled = True\n")
        (repo / "dist").mkdir()
        (repo / "dist/server.js").write_text("// build output\n")
        (repo / "link.py").symlink_to("/etc/passwd")
        patch_agent.git(repo, "add", ".")
        patch_agent.git(repo, "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", "tracked source")
        revision = patch_agent.git(repo, "rev-parse", "HEAD").decode().strip()
        (repo / "main.py").write_text("enabled = False\n")

        target = self.workspace / "source"
        patch_agent.materialize(repo, revision, target)
        self.assertEqual((target / "main.py").read_text(), "enabled = True\n")
        self.assertEqual(list(target.iterdir()), [target / "main.py"])

    def test_resume_uses_the_recorded_session_and_isolates_agent_credentials(self):
        self.events.write_text('{"sessionID":"ses_original"}\n{"interrupted":')
        # Each model runs with its provider's key, under the name OpenCode reads for it.
        for model, qualified, key_env in (("model/id", "openrouter/model/id", "OPENROUTER_API_KEY"),
                                          ("openrouter/vendor/x:free", "openrouter/vendor/x:free", "OPENROUTER_API_KEY"),
                                          ("zai-coding-plan/glm-5.4", "zai-coding-plan/glm-5.4", "ZHIPU_API_KEY")):
            with (self.subTest(model=model),
                  patch.dict("os.environ", {"GITHUB_TOKEN": "do-not-forward", "ADMIN_TOKEN": "do-not-forward"}),
                  patch.object(patch_agent.subprocess, "run") as run):
                patch_agent.run(self.job, self.workspace, Path("/usr/local/bin/opencode1"), "model-key", model, "repair")
            args, kwargs = run.call_args
            self.assertIn("--pure", args[0])
            self.assertEqual(args[0][args[0].index("--model") + 1], qualified)
            self.assertEqual(args[0][-3:], ["--session", "ses_original", "repair"])
            env = kwargs["env"]
            self.assertNotIn("GITHUB_TOKEN", env)
            self.assertNotIn("ADMIN_TOKEN", env)
            self.assertEqual(env[key_env], "model-key")
            self.assertNotIn("ZHIPU_API_KEY" if key_env == "OPENROUTER_API_KEY" else "OPENROUTER_API_KEY", env)
            config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(config["permission"]["*"], "deny")
            self.assertEqual(config["permission"]["edit"]["*"], "deny")
            self.assertEqual(config["permission"]["external_directory"], "deny")

    def test_an_unknown_model_is_refused_before_the_session_starts(self):
        with patch.object(patch_agent.subprocess, "run") as run:
            for model in ("not a model", "just-a-model", "unknown/vendor/model", "https://example.com/x"):
                with self.subTest(model=model), self.assertRaises(ValueError):
                    patch_agent.run(self.job, self.workspace, Path("/usr/local/bin/opencode1"), "model-key", model, "repair")
        run.assert_not_called()

    def test_proposal_requires_a_successful_source_read_and_valid_syntax(self):
        source = self.workspace / "source"
        source.mkdir()
        (source / "main.py").write_text("enabled = True\n")
        proposal = self.workspace / "proposal.json"
        edit = {"path": "main.py", "before": "True", "after": "False"}
        proposal.write_text(json.dumps({"edits": [edit]}))
        with self.assertRaises(ValueError):
            patch_agent.read_proposal(self.workspace, self.events)
        self.events.write_text(json.dumps({"type": "tool_use", "part": {"tool": "read", "state": {
            "status": "completed", "input": {"filePath": "source/main.py"}}}}))
        self.assertEqual(patch_agent.read_proposal(self.workspace, self.events), {"main.py": "enabled = False\n"})
        proposal.write_text(json.dumps({"edits": [{**edit, "after": "invalid syntax"}]}))
        with self.assertRaises(ValueError):
            patch_agent.read_proposal(self.workspace, self.events)
