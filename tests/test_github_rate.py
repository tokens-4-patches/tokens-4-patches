import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import github_rate


class GithubRateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)

    def test_headers_update_the_live_snapshot(self):
        github_rate.record({
            "x-ratelimit-limit": "5000", "x-ratelimit-remaining": "4987",
            "x-ratelimit-used": "13", "x-ratelimit-reset": "1700000000",
            "x-ratelimit-resource": "core",
        }, state=self.state, now=100)
        view = github_rate.snapshot(state=self.state, now=101)
        core = view["resources"]["core"]
        self.assertEqual(core["limit"], 5000)
        self.assertEqual(core["used"], 13)
        self.assertEqual(core["remaining"], 4987)
        self.assertEqual(view["source"], "live")

    def test_responses_without_headers_fall_back_to_a_local_count(self):
        github_rate.record(None, state=self.state, resource="core", now=100)
        view = github_rate.snapshot(state=self.state, now=101)
        core = view["resources"]["core"]
        self.assertEqual(core["used"], 1)
        self.assertEqual(core["limit"], 5000)
        self.assertEqual(view["source"], "local")

    def test_snapshot_merges_the_rate_limit_endpoint(self):
        payload = {"resources": {
            "core": {"limit": 5000, "remaining": 4000, "used": 1000, "reset": 1700000000},
            "search": {"limit": 30, "remaining": 20, "used": 10, "reset": 1700000010},
        }}
        with patch.object(github_rate, "_fetch", return_value=payload):
            view = github_rate.snapshot("token", self.state, now=200)
        self.assertEqual(view["resources"]["core"]["used"], 1000)
        self.assertEqual(view["resources"]["search"]["limit"], 30)
        self.assertEqual(view["source"], "live")

    def test_a_failed_live_refresh_keeps_the_cached_snapshot(self):
        github_rate.record({
            "x-ratelimit-limit": "5000", "x-ratelimit-remaining": "4999",
        }, state=self.state, now=100)
        with patch.object(github_rate, "_fetch", side_effect=OSError("offline")):
            view = github_rate.snapshot("token", self.state, max_age=1, now=200)
        self.assertEqual(view["resources"]["core"]["remaining"], 4999)
        self.assertIn("error", view)


if __name__ == "__main__":
    unittest.main()
