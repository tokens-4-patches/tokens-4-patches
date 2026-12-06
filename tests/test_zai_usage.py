import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import zai_usage


class ZaiUsageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_normalize_maps_the_five_hour_and_weekly_windows(self):
        snapshot = zai_usage.normalize({
            "code": 200, "success": True,
            "data": {
                "level": "lite",
                "limits": [
                    {"type": "CREDIT_LIMIT", "unit": 3, "usage": 2000,
                     "currentValue": 140, "remaining": 1859, "percentage": 7,
                     "nextResetTime": 1796609113074},
                    {"type": "CREDIT_LIMIT", "unit": 6, "usage": 10000,
                     "currentValue": 4268, "remaining": 5731, "percentage": 42,
                     "nextResetTime": 1797035718983},
                    {"type": "TIME_LIMIT", "unit": 5, "usage": 100,
                     "currentValue": 38, "remaining": 62, "percentage": 38,
                     "nextResetTime": 1797035718983},
                ],
            },
        })
        self.assertEqual(snapshot["plan"]["level"], "lite")
        five = snapshot["limits"]["five_hour"]
        self.assertEqual((five["used"], five["total"], five["remaining"]), (140, 2000, 1859))
        self.assertEqual(five["percentage"], 7.0)
        self.assertEqual(five["reset"], 1796609113074)
        weekly = snapshot["limits"]["weekly"]
        self.assertEqual(weekly["percentage"], 42.7)
        self.assertEqual(snapshot["limits"]["monthly_tools"]["used"], 38)

    def test_unknown_windows_are_ignored(self):
        with self.assertRaises(zai_usage.UsageError):
            zai_usage.normalize({
                "code": 200, "success": True,
                "data": {"level": "pro", "limits": [
                    {"unit": 9, "usage": 10, "currentValue": 1, "percentage": 10},
                ]},
            })

    def test_rejected_key_has_a_safe_message(self):
        with self.assertRaises(zai_usage.UsageError) as caught:
            zai_usage.normalize({"code": 1001, "success": False,
                                 "msg": "Authentication parameter not received"})
        self.assertIn("API key", str(caught.exception))
        self.assertNotIn("Authentication parameter", str(caught.exception))

    def test_refresh_writes_a_cache_without_the_key(self):
        payload = {"plan": {"level": "lite"},
                   "limits": {"five_hour": {"name": "five_hour", "label": "5-hour quota",
                                            "used": 1, "total": 2, "remaining": 1,
                                            "percentage": 50.0, "reset": 1000}}}
        with patch.object(zai_usage, "_fetch", return_value=payload):
            snapshot = zai_usage.refresh(self.root, key="secret-value", now=100)
        self.assertEqual(snapshot["source"], "live")
        self.assertEqual(snapshot["updated_at"], 100)
        self.assertEqual(snapshot["limits"]["five_hour"]["percentage"], 50.0)
        saved = zai_usage.cache_path(self.root).read_text()
        self.assertNotIn("secret-value", saved)
        self.assertEqual(zai_usage.read_snapshot(self.root)["limits"]["five_hour"]["used"], 1)

    def test_a_failed_refresh_keeps_the_last_good_snapshot(self):
        payload = {"plan": {"level": "lite"},
                   "limits": {"weekly": {"name": "weekly", "label": "Weekly quota",
                                         "used": 10, "total": 100, "remaining": 90,
                                         "percentage": 10.0, "reset": 1000}}}
        with patch.object(zai_usage, "_fetch", return_value=payload):
            zai_usage.refresh(self.root, key="key", now=100)
        with patch.object(zai_usage, "_fetch", side_effect=zai_usage.UsageError("Could not reach Z.AI.")):
            snapshot = zai_usage.refresh(self.root, key="key", now=200)
        self.assertEqual(snapshot["source"], "live")
        self.assertEqual(snapshot["updated_at"], 100)
        self.assertEqual(snapshot["attempted_at"], 200)
        self.assertEqual(snapshot["limits"]["weekly"]["used"], 10)
        self.assertEqual(snapshot["error"], "Could not reach Z.AI.")

    def test_a_missing_key_marks_the_cache_unavailable(self):
        with patch.object(zai_usage.providers, "key", return_value=""):
            snapshot = zai_usage.refresh(self.root, now=100)
        self.assertEqual(snapshot["source"], "unavailable")
        self.assertFalse(snapshot["configured"])
        self.assertIn("No Z.AI", snapshot["error"])
        self.assertEqual(zai_usage.read_snapshot(self.root)["source"], "unavailable")

    def test_empty_state_reads_as_unavailable(self):
        snapshot = zai_usage.read_snapshot(self.root)
        self.assertEqual(snapshot["source"], "unavailable")
        self.assertEqual(snapshot["limits"], {})


if __name__ == "__main__":
    unittest.main()