import fcntl
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import scan_resume


class ScanResumeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'config').mkdir()
        (self.root / 'state').mkdir()
        (self.root / 'config/repos.txt').write_text('owner/project\n')

    def add_run(self, events, started_at='2026-02-01T10:00:00+00:00'):
        work = self.root / 'runs/owner-project'
        work.mkdir(parents=True)
        (work / 'meta.json').write_text(json.dumps({'repo': 'owner/project', 'started_at': started_at}))
        (work / 'events.jsonl').write_text(''.join(json.dumps(event) + '\n' for event in events))

    def cycle_ended_at(self, value):
        (self.root / 'state/loop.json').write_text(json.dumps({'last_run': value}))

    def test_resumes_an_interruption_since_the_last_completed_cycle(self):
        self.cycle_ended_at(1769939999)   # 2026-02-01T09:59:59Z
        self.add_run([
            {'ts': '2026-02-01T10:01:00Z', 'phase': '2', 'state': 'done', 'exit': 0},
            {'ts': '2026-02-01T10:02:00Z', 'phase': '3', 'state': 'running', 'exit': 0},
        ])
        self.assertEqual(list(scan_resume.interrupted(self.root)), [('owner/project', '3 4')])

    def test_does_not_auto_resume_an_interruption_superseded_by_a_cycle(self):
        self.cycle_ended_at(1769943720)   # 2026-02-01T10:22:00Z
        self.add_run([{'ts': '2026-02-01T10:02:00Z', 'phase': '3', 'state': 'running', 'exit': 0}])
        self.assertEqual(list(scan_resume.interrupted(self.root)), [])

    def test_resumes_workspace_preparation_from_the_start(self):
        self.add_run([{'ts': '2026-02-01T10:00:01Z', 'phase': '', 'state': 'running', 'exit': 0}])
        self.assertEqual(list(scan_resume.interrupted(self.root)), [('owner/project', '1 2 3 4')])

    def test_explicit_resume_includes_an_interruption_superseded_by_a_cycle(self):
        self.cycle_ended_at(1769943720)   # 2026-02-01T10:22:00Z
        self.add_run([{'ts': '2026-02-01T10:02:00Z', 'phase': '3', 'state': 'running', 'exit': 0}])
        self.assertEqual(list(scan_resume.interrupted(self.root)), [])
        with (self.root / 'state/loop.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(scan_resume.queue(self.root, 'owner/project'), ('owner/project', '3 4', True))
        marker = self.root / 'state/run-now/owner%2Fproject'
        self.assertEqual(marker.read_text().splitlines(), ['owner/project', 'phases=3 4', 'resume=1'])


if __name__ == '__main__':
    unittest.main()
