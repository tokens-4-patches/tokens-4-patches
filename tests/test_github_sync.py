import fcntl
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import github_sync


class GitHubSyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.db = self.state / "findings.sqlite3"
        self.at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.ghsa = "GHSA-2345-6789-cfgh"
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("CREATE TABLE submissions (finding_key TEXT PRIMARY KEY, data TEXT NOT NULL)")
        for number in (1, 2):
            self.submission(f"a/b#CC-{number}")

    def submission(self, key, value=None):
        value = value or {"status": "submitted", "repo": "a/b", "finding": key.split("#")[1],
                          "ghsa_id": self.ghsa}
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO submissions VALUES (?, ?)", (key, json.dumps(value)))

    def status(self, key=github_sync.SYNC_KEY):
        return github_sync.read_status(self.db).get(key)

    def run_at(self, at, fetch, limit=50):
        with (patch.object(github_sync, "now", return_value=at),
              patch.object(github_sync, "fetch_advisory", fetch)):
            return github_sync.sync_once(self.db, "token", limit)

    def test_closed_advisory_replaces_the_cached_draft_state(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM submissions WHERE finding_key='a/b#CC-2'")
        github_sync.write_status(self.db, "a/b#CC-1", {
            "ghsa_id": self.ghsa, "state": "draft", "checked_at": github_sync.stamp(self.at - timedelta(hours=1))})
        fetch = lambda *args, **kwargs: {"state": "closed", "updated_at": "2026-01-01", "headers": {}}
        self.run_at(self.at, fetch, limit=1)
        record = self.status("a/b#CC-1")
        self.assertEqual(record["state"], "closed")
        self.assertIsNone(record["error"])

    def test_cache_poll_interval_and_conditional_304(self):
        calls = []

        def fetch(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                return {"state": "closed", "updated_at": "2026-01-01",
                        "headers": {"ETag": '"v1"', "X-Poll-Interval": "1800"}}
            if len(calls) == 2:
                return {"state": "draft", "headers": {}}
            return {"not_modified": True, "headers": {}}

        self.run_at(self.at, fetch, limit=1)
        self.run_at(self.at + timedelta(minutes=10), fetch, limit=1)
        self.run_at(self.at + timedelta(minutes=11), fetch, limit=1)
        self.assertEqual(len(calls), 2)
        self.run_at(self.at + timedelta(minutes=30), fetch, limit=1)
        self.assertEqual(calls[-1][3], '"v1"')
        record = self.status("a/b#CC-1")
        self.assertEqual(record["state"], "closed")
        self.assertIsNone(record["error"])
        self.assertEqual(record["etag"], '"v1"')

    def test_accepted_advisory_polls_faster_until_the_fork_appears(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM submissions WHERE finding_key='a/b#CC-2'")
        waiting = {"state": "draft", "accepted": True, "private_fork": None,
                   "headers": {"ETag": '"v1"'}}
        ready = {**waiting, "private_fork": {"name": "a/private-fork", "id": 1}}
        responses = iter([waiting, {"not_modified": True, "headers": {"X-Poll-Interval": "180"}}, ready])
        fetch = lambda *args, **kwargs: next(responses)

        self.assertFalse(self.run_at(self.at, fetch))
        self.assertFalse(self.run_at(self.at + timedelta(minutes=1), fetch))
        self.assertFalse(self.run_at(self.at + timedelta(minutes=2), fetch))
        self.assertFalse(self.run_at(self.at + timedelta(minutes=4), fetch))
        self.assertTrue(self.run_at(self.at + timedelta(minutes=5), fetch))
        record = self.status("a/b#CC-1")
        self.assertEqual(record["next_check_at"], github_sync.stamp(self.at + timedelta(minutes=15)))

    def test_rate_limit_stops_batch_and_persists_cooldown(self):
        calls = []

        def fetch(*args, **kwargs):
            calls.append(args)
            raise HTTPError("https://api.github.com", 429, "limited", {
                "Retry-After": "7200", "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int((self.at + timedelta(hours=3)).timestamp()))}, None)

        self.run_at(self.at, fetch)
        self.assertEqual(len(calls), 1)
        status = self.status()
        self.assertEqual(status["retry_at"], github_sync.stamp(self.at + timedelta(hours=3)))
        with patch.object(github_sync, "now", return_value=self.at + timedelta(minutes=1)):
            github_sync.sync_once(self.db, "")
        self.assertEqual(self.status()["retry_at"], status["retry_at"])
        self.run_at(self.at + timedelta(hours=2), fetch)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.status()["error"], "GitHub rate limit reached (HTTP 429)")
        self.run_at(self.at + timedelta(hours=3), fetch)
        self.assertEqual(len(calls), 2)

    def test_404_is_per_resource_and_retries_much_less_often(self):
        calls = []

        def fetch(*args, **kwargs):
            calls.append(args)
            raise HTTPError("https://api.github.com", 404, "missing", {}, None)

        self.run_at(self.at, fetch)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(self.status())
        self.run_at(self.at + timedelta(hours=5), fetch)
        self.assertEqual(len(calls), 2)
        self.run_at(self.at + timedelta(hours=6), fetch)
        self.assertEqual(len(calls), 4)
        record = self.status("a/b#CC-1")
        self.assertEqual(record["next_check_at"], github_sync.stamp(self.at + timedelta(hours=18)))

    def test_network_failure_stops_batch_and_preserves_previous(self):
        key = "a/b#CC-1"
        github_sync.write_status(self.db, key, {
            "ghsa_id": self.ghsa, "state": "published", "updated_at": "yesterday"})
        calls = []

        def fetch(*args, **kwargs):
            calls.append(args)
            raise OSError("secret details")

        self.run_at(self.at, fetch)
        self.assertEqual(len(calls), 1)
        record = self.status(key)
        self.assertEqual(record["state"], "published")
        self.assertEqual(record["error"], "GitHub status unavailable")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            data = json.loads(conn.execute(
                "SELECT data FROM submissions WHERE finding_key=?", (key,)).fetchone()[0])
        self.assertEqual(data["status"], "submitted")

    def test_http_304_uses_if_none_match_and_retains_headers(self):
        headers = Message()
        headers["X-Poll-Interval"] = "900"
        error = HTTPError("https://api.github.com", 304, "Not Modified", headers, io.BytesIO())
        with patch.object(github_sync.urllib.request, "build_opener") as opener:
            opener.return_value.open.side_effect = error
            result = github_sync.fetch_advisory("token", "a/b", self.ghsa, '"tag"')
            request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.get_header("If-none-match"), '"tag"')
        self.assertTrue(result["not_modified"])
        self.assertEqual(result["headers"]["X-Poll-Interval"], "900")

    def test_overlapping_workers_do_not_fetch(self):
        with (self.state / "github-sync.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(github_sync, "fetch_advisory") as fetch:
                github_sync.sync_once(self.db, "token")
                fetch.assert_not_called()

    def test_token_missing_and_auth_failure_do_not_leak_secrets(self):
        github_sync.sync_once(self.db, "")
        self.assertEqual(self.status()["error"], "GitHub token not configured")
        self.run_at(self.at, lambda *args, **kwargs: (_ for _ in ()).throw(
            HTTPError("url", 403, "token", {}, None)))
        status = self.status()
        self.assertEqual(status["error"], "GitHub returned HTTP 403")
        self.assertNotIn("token", json.dumps(status))


if __name__ == "__main__":
    unittest.main()
