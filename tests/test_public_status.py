import fcntl
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from functools import partial
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from serve_status import Handler, public_status  # noqa: E402
from snapshot_cache import SnapshotCache  # noqa: E402

UNAVAILABLE = {"status": "unavailable", "next_run": None, "queue": None}

class PublicStatusTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.runs = Path(self.tmp.name) / "runs"
        self.db = Path(self.tmp.name) / "opencode.db"
        self.config = Path(self.tmp.name) / "repos.txt"
        self.config.write_text("# project pool\nacme/active\nhttps://github.com/acme/new.git\nacme/new\ninvalid\n")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT)")
            conn.execute("CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, data TEXT)")
        self.work = self.runs / "active"
        self.work.mkdir(parents=True)
        (self.work / "meta.json").write_text(json.dumps({
            "repo": "acme/active", "model": "private-model", "host": "private-host"
        }))
        (self.work / "events.jsonl").write_text(json.dumps({
            "phase": 6, "state": "running", "ts": "2026-01-01T00:00:00Z", "exit": 0
        }) + "\n")
        findings = self.work / "itemdb" / "findings" / "CONFIRMED"
        findings.mkdir(parents=True)
        (findings / "secret-finding.md").write_text("sensitive evidence")
        (self.work / ".lock").touch()
        finished = self.runs / "finished"
        finished.mkdir()
        (finished / "meta.json").write_text(json.dumps({"repo": "acme/finished"}))
        (finished / ".lock").touch()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_only_locked_repos_are_public(self) -> None:
        self.assertEqual(public_status(self.runs, self.db, self.config),
                         {"running": [], "pool": ["acme/active", "acme/new"], "spend_usd": [], "total_spend_usd": 0.0, "cycle": UNAVAILABLE})
        with (self.work / ".lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(public_status(self.runs, self.db, self.config),
                             {"running": ["acme/active"], "pool": ["acme/active", "acme/new"], "spend_usd": [], "total_spend_usd": 0.0, "cycle": UNAVAILABLE})
        self.assertEqual(public_status(self.runs, self.db, self.config),
                         {"running": [], "pool": ["acme/active", "acme/new"], "spend_usd": [], "total_spend_usd": 0.0, "cycle": UNAVAILABLE})

    def test_spend_includes_finished_and_child_sessions_without_private_data(self) -> None:
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany("INSERT INTO session VALUES (?, ?)", [
                ("parent", str(self.work)), ("child", str(self.work)),
                ("finished", str(self.runs / "finished")),
                ("other", str(self.runs / "not-a-workspace")),
            ])
            def message(mid, sid, role, provider, cost):
                return (mid, sid, json.dumps({"role": role, "providerID": provider,
                                              "cost": cost, "secret": "do not expose"}))
            conn.executemany("INSERT INTO message VALUES (?, ?, ?)", [
                message("1", "parent", "assistant", "openrouter", 0.1),
                message("2", "child", "assistant", "openrouter", 0.02),
                message("3", "finished", "assistant", "openrouter", 0.3),
                message("4", "other", "assistant", "openrouter", 99),
                message("5", "parent", "user", "openrouter", 99),
                message("6", "parent", "assistant", "other", 99),
                message("7", "parent", "assistant", "openrouter", -1),
                ("8", "parent", "bad json"),
            ])
        expected = {"running": [], "pool": ["acme/active", "acme/new"], "cycle": UNAVAILABLE, "total_spend_usd": 0.42, "spend_usd": [
            {"repo": "acme/active", "estimated_usd": 0.12},
        ]}
        self.assertEqual(public_status(self.runs, self.db, self.config), expected)
        self.assertEqual(public_status(self.runs, self.db, self.config), expected)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE message SET data = ? WHERE id = '1'", (json.dumps({
                "role": "assistant", "providerID": "openrouter", "cost": 0.15
            }),))
        self.assertEqual(public_status(self.runs, self.db, self.config)["spend_usd"][0]["estimated_usd"], 0.17)

    def test_unavailable_database_is_not_zero(self) -> None:
        self.assertEqual(public_status(self.runs, self.db.with_name("missing"), self.config),
                         {"running": [], "pool": ["acme/active", "acme/new"], "spend_usd": None, "total_spend_usd": None, "cycle": UNAVAILABLE})
        self.assertFalse(self.db.with_name("missing").exists())
        incompatible = self.db.with_name("incompatible")
        with closing(sqlite3.connect(incompatible)):
            pass
        self.assertIsNone(public_status(self.runs, incompatible, self.config)["spend_usd"])

    def test_patch_sources_use_the_same_public_activity_and_spend_fields(self) -> None:
        state = self.runs.parent / "state"
        jobs = self.runs.parent / "worker"
        job = jobs / "private-job"
        job.mkdir(parents=True)
        (job / "job.json").write_text(json.dumps({"repo": "acme/new", "status": "publishing"}))
        (job / "job.lock").touch()
        for root, repo in ((job, "acme/new"), (state, "acme/active")):
            agent = root / "patch-agents" / "private-session"
            workspace = agent / "workspace"
            workspace.mkdir(parents=True)
            (workspace / "brief.json").write_text(json.dumps({"repo": repo, "advisory": "private-advisory"}))
            (agent / "agent.lock").touch()
            db = agent / "data/opencode/opencode.db"
            db.parent.mkdir(parents=True)
            db.write_bytes(self.db.read_bytes())
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("INSERT INTO session VALUES (?, ?)", ("retry", str(workspace)))
                conn.execute("INSERT INTO message VALUES (?, ?, ?)", ("1", "retry", json.dumps({
                    "role": "assistant", "providerID": "openrouter", "cost": 0.024,
                })))

        def snapshot():
            return public_status(self.runs, self.db, self.config, state, jobs)

        with (job / "job.lock").open() as publishing, (agent / "agent.lock").open() as preparing:
            fcntl.flock(publishing, fcntl.LOCK_EX)
            fcntl.flock(preparing, fcntl.LOCK_EX)
            result = snapshot()
            self.assertEqual(result["running"], ["acme/active", "acme/new"])
            self.assertEqual(result["total_spend_usd"], 0.048)
            self.assertEqual(result["spend_usd"], [{"repo": repo, "estimated_usd": 0.024} for repo in result["running"]])
            self.assertNotRegex(json.dumps(result), "private|publishing|advisory|patch")
            self.config.with_name("target-visibility.json").write_text('{"acme/active":false}')
            self.assertEqual(snapshot()["running"], ["acme/new"])
        self.assertEqual(snapshot()["running"], [])
        self.assertEqual(snapshot()["total_spend_usd"], 0.048)

    def test_a_direct_run_is_visible_before_meta_json_is_written(self) -> None:
        fresh = self.runs / "fresh"
        fresh.mkdir()
        (fresh / "sandbox-isolation.json").write_text(json.dumps({"repo": "acme/new"}))
        (fresh / ".lock").touch()
        with (fresh / ".lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(public_status(self.runs, self.db, self.config)["running"],
                             ["acme/new"])

    def test_non_object_workspace_metadata_is_skipped(self) -> None:
        (self.work / "meta.json").write_text("null")
        with (self.work / ".lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            status = public_status(self.runs, self.db, self.config)
            self.assertEqual(status["running"], [])
            self.assertEqual(status["pool"], ["acme/active", "acme/new"])

    def test_visibility_hides_active_target_including_queue_and_spend_row(self) -> None:
        self.config.with_name("target-visibility.json").write_text('{"acme/active":false}')
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO session VALUES (?, ?)", ("session", str(self.work)))
            conn.execute("INSERT INTO message VALUES (?, ?, ?)", (
                "message", "session", json.dumps({"role": "assistant", "providerID": "openrouter", "cost": 1.25})
            ))
        state = self.runs.parent / "state"
        state.mkdir()
        (state / "loop.json").write_text('{"enabled":true,"status":"running"}')
        (state / "cycle-queue.json").write_text('["acme/active","acme/new"]')
        with (self.work / ".lock").open("r") as work_lock, (state / "loop.lock").open("w") as loop_lock:
            fcntl.flock(work_lock, fcntl.LOCK_EX)
            fcntl.flock(loop_lock, fcntl.LOCK_EX)
            self.assertEqual(public_status(self.runs, self.db, self.config), {
                "running": [], "pool": ["acme/new"], "spend_usd": [], "total_spend_usd": 1.25,
                "cycle": {"status": "running", "next_run": None, "queue": ["acme/new"]},
            })

    def test_malformed_visibility_fails_closed(self) -> None:
        self.config.with_name("target-visibility.json").write_text('{broken')
        self.assertEqual(public_status(self.runs, self.db, self.config), {
            "running": [], "pool": None, "spend_usd": None, "total_spend_usd": None, "cycle": UNAVAILABLE,
        })

    def test_pool_changes_and_unavailable_config(self) -> None:
        self.config.write_text("acme/finished\n")
        self.assertEqual(public_status(self.runs, self.db, self.config)["pool"], ["acme/finished"])
        self.config.unlink()
        self.assertIsNone(public_status(self.runs, self.db, self.config)["pool"])

    def test_cycle_exposes_only_live_schedule_and_allowlisted_queue(self) -> None:
        state = self.runs.parent / "state"
        state.mkdir()
        (state / "loop.lock").touch()
        (state / "loop.json").write_text(json.dumps({"status": "waiting", "enabled": True, "next_run": 1800000000, "private": "secret"}))
        self.assertEqual(public_status(self.runs, self.db, self.config)["cycle"], {"status": "offline", "next_run": None, "queue": None})
        with (state / "loop.lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            cycle = public_status(self.runs, self.db, self.config)["cycle"]
            self.assertEqual(cycle, {"status": "waiting", "next_run": 1800000000, "queue": ["acme/active", "acme/new", "acme/new"]})
            (state / "loop.json").write_text(json.dumps({"status": "running", "enabled": True, "next_run": 1800000000}))
            (state / "cycle-queue.json").write_text(json.dumps(["acme/new", "private/repo", {"secret": "do not expose"}]))
            self.assertEqual(public_status(self.runs, self.db, self.config)["cycle"],
                             {"status": "running", "next_run": None, "queue": ["acme/new"]})
            (state / "loop.json").write_text(json.dumps({"status": "disabled", "enabled": False, "next_run": 1800000000}))
            self.assertEqual(public_status(self.runs, self.db, self.config)["cycle"], {"status": "disabled", "next_run": None, "queue": None})
            (state / "loop.json").write_text('{malformed')
            self.assertEqual(public_status(self.runs, self.db, self.config)["cycle"], UNAVAILABLE)

    def test_waiting_order_uses_least_recent_completion(self) -> None:
        self.config.write_text("acme/active\nacme/new\n")
        state = self.runs.parent / "state"
        state.mkdir()
        (state / "loop.lock").touch()
        (state / "loop.json").write_text(json.dumps({"status": "waiting", "enabled": True, "next_run": 1800000000}))
        with closing(sqlite3.connect(state / "findings.sqlite3")) as db, db:
            db.execute("CREATE TABLE scan_order (repo TEXT PRIMARY KEY COLLATE NOCASE, "
                       "last_finished_at REAL NOT NULL, last_status INTEGER, runs INTEGER NOT NULL DEFAULT 0)")
            db.execute("INSERT INTO scan_order VALUES ('acme/active', 2, 0, 1)")
            db.execute("INSERT INTO scan_order VALUES ('acme/new', 1, 0, 1)")
        with (state / "loop.lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            cycle = public_status(self.runs, self.db, self.config)["cycle"]
            self.assertEqual(cycle, {"status": "waiting", "next_run": 1800000000,
                                     "queue": ["acme/new", "acme/active"]})

    def test_both_public_endpoints_only_return_allowlisted_data(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, runs_dir=self.runs, spend_db=self.db, config=self.config))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with (self.work / ".lock").open("r") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                for endpoint in ("status", "status.json"):
                    with urlopen(f"http://127.0.0.1:{server.server_port}/{endpoint}") as response:
                        self.assertEqual(json.load(response), {"running": ["acme/active"],
                                                                "pool": ["acme/active", "acme/new"], "spend_usd": [], "total_spend_usd": 0.0, "cycle": UNAVAILABLE})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_repeated_status_readers_share_one_build(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(
            Handler, runs_dir=self.runs, spend_db=self.db, config=self.config,
            status_cache=SnapshotCache(30)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch("serve_status.public_status", wraps=public_status) as build:
                with urlopen(f"http://127.0.0.1:{server.server_port}/status.json") as response:
                    first = response.read()
                with urlopen(f"http://127.0.0.1:{server.server_port}/status.json") as response:
                    second = response.read()
            self.assertEqual(first, second)
            self.assertEqual(build.call_count, 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_usage_endpoint_exposes_only_aggregate_models_and_tokens(self) -> None:
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO session VALUES (?, ?)", ("usage", str(self.work)))
            conn.execute("INSERT INTO message VALUES (?, ?, ?)", ("usage", "usage", json.dumps({
                "role": "assistant", "providerID": "zai-coding-plan", "modelID": "glm-5.3-flash",
                "cost": 0, "tokens": {"total": 3000, "input": 1000, "output": 500, "reasoning": 100,
                                       "cache": {"read": 1400, "write": 0}},
                "time": {"created": 1796471364000}, "secret": "do not expose",
            })))
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, runs_dir=self.runs, spend_db=self.db, config=self.config))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{server.server_port}/usage.json") as response:
                usage = json.load(response)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertEqual(usage["totals"]["tokens"], 3000)
        # The default Lite plan prices this GLM-5.3-Flash sample at half the
        # published credit rate (the sample is a Saturday).
        self.assertAlmostEqual(usage["totals"]["estimated_usd"], 0.0001637446)
        self.assertEqual([model["id"] for model in usage["models"]], ["zai-coding-plan/glm-5.3-flash"])
        rendered = json.dumps(usage)
        self.assertNotIn(str(self.work), rendered)
        self.assertNotIn("do not expose", rendered)
        self.assertNotIn("acme/active", rendered)

    def test_react_page_and_assets_are_served_locally(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, runs_dir=self.runs, spend_db=self.db, config=self.config))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for endpoint, content_type in (("/", "text/html"), ("/index.html", "text/html"), ("/ui.js", "text/javascript"), ("/ui.css", "text/css"), ("/t4p.png", "image/png")):
                with urlopen(f"http://127.0.0.1:{server.server_port}{endpoint}") as response:
                    self.assertTrue(response.headers["Content-Type"].startswith(content_type))
                    self.assertEqual(response.headers["Cache-Control"], "no-cache")
                    body = response.read()
                    self.assertTrue(body)
                    if content_type == "text/html":
                        self.assertIn(b'/ui.js?v=1', body)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
