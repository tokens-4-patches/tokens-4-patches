import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import patch_retry


class PatchRetryTest(unittest.TestCase):
    repo = "owner/project"
    ghsa = "GHSA-2345-6789-cfgh"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)

    def save(self, **job):
        directory = patch_retry.job_directory(self.state, self.repo, self.ghsa)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "job.json").write_text(json.dumps({"repo": self.repo, "ghsa": self.ghsa, **job}))
        return directory / "job.json"

    def test_a_temporary_error_is_marked_for_the_worker_to_retry(self):
        path = self.save(status="retryable_error", step="Could not complete the recorded job step.")
        self.assertEqual(patch_retry.request(self.state, self.repo, self.ghsa, now=100),
                         {"status": "retry_requested"})
        job = json.loads(path.read_text())
        self.assertEqual(job["status"], "retry_requested")
        self.assertEqual(job["step"], patch_retry.REQUESTED_STEP)
        self.assertEqual(job["retry_requested_at"], 100)
        # Pressing the button twice is harmless.
        self.assertEqual(patch_retry.request(self.state, self.repo, self.ghsa),
                         {"status": "retry_requested"})

    def test_a_job_that_is_not_waiting_for_a_retry_is_rejected(self):
        self.save(status="pull_request_opened")
        with self.assertRaisesRegex(patch_retry.RetryError, "not waiting for a manual retry"):
            patch_retry.request(self.state, self.repo, self.ghsa)

    def test_a_missing_or_mismatched_job_is_rejected(self):
        with self.assertRaisesRegex(patch_retry.RetryError, "no longer available"):
            patch_retry.request(self.state, self.repo, self.ghsa)
        self.save(status="retryable_error")
        with self.assertRaisesRegex(patch_retry.RetryError, "no longer available"):
            patch_retry.request(self.state, "other/project", self.ghsa)


if __name__ == "__main__":
    unittest.main()
