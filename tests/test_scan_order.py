import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import scan_order


class ScanOrderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pool = ["owner/new", "owner/old", "owner/middle"]

    def test_missing_history_keeps_configuration_order(self):
        self.assertEqual(scan_order.ordered(self.pool, scan_order.history(scan_order.database(self.root))), self.pool)

    def test_completed_targets_move_to_the_end(self):
        scan_order.record(self.root, "owner/new", 0, now=100)
        scan_order.record(self.root, "owner/old", 0, now=50)
        history = scan_order.history(scan_order.database(self.root))
        self.assertEqual(scan_order.ordered(self.pool, history),
                         ["owner/middle", "owner/old", "owner/new"])

    def test_history_is_case_insensitive(self):
        scan_order.record(self.root, "Owner/New", 0, now=100)
        history = scan_order.history(scan_order.database(self.root))
        self.assertEqual(scan_order.ordered(["OWNER/NEW", "owner/other"], history),
                         ["owner/other", "OWNER/NEW"])

    def test_recording_the_same_target_updates_it(self):
        scan_order.record(self.root, "owner/new", 1, now=10)
        scan_order.record(self.root, "owner/new", 0, now=20)
        history = scan_order.history(scan_order.database(self.root))
        self.assertEqual(history["owner/new"], 20)
        self.assertEqual(scan_order.ordered(self.pool, history)[-1], "owner/new")

    def test_unreadable_history_falls_back_to_an_empty_map(self):
        db = scan_order.database(self.root)
        db.parent.mkdir(parents=True)
        db.write_text("not a database")
        self.assertEqual(scan_order.history(db), {})


if __name__ == "__main__":
    unittest.main()
