import fcntl
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import run_now


class RunNowTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / 'config/repos.txt'
        self.config.parent.mkdir()
        self.config.write_text('owner/project\nother/repo\n')
        self.t4p = self.root / 't4p'
        self.t4p.write_text('#!/bin/sh\n')

    def start(self, repo='owner/project', **extra):
        calls = []

        def runner(command, **kwargs):
            calls.append((command, kwargs))
            return SimpleNamespace(returncode=0, stdout='', stderr='')

        result = run_now.start(self.root, self.config, repo, t4p=self.t4p,
                               runner=runner, token='abc123', **extra)
        return result, calls

    def test_start_builds_a_transient_unit_for_the_pool_target(self):
        result, calls = self.start()
        self.assertEqual(result, {'repo': 'owner/project',
                                  'unit': 'tokens-4-patches-run-owner-project-abc123'})
        command, kwargs = calls[0]
        self.assertEqual(command[0:4], ['systemd-run', '--user', '--collect', '--quiet'])
        self.assertIn('--setenv=T4P_DATA_ROOT=' + str(self.root), command)
        self.assertIn('--setenv=T4P_USE_TARGET_PHASES=1', command)
        self.assertEqual(command[-3:], [str(self.t4p), 'run', 'owner/project'])
        self.assertEqual(kwargs, {'capture_output': True, 'text': True, 'timeout': 20})

    def test_a_target_that_is_already_running_is_rejected(self):
        work = self.root / 'runs/owner-project'
        work.mkdir(parents=True)
        with (work / '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(run_now.StartError) as caught:
                self.start()
        self.assertEqual(caught.exception.status, 409)
        self.assertIn('already running', str(caught.exception))

    def test_targets_outside_the_pool_are_rejected(self):
        with self.assertRaises(run_now.StartError) as caught:
            self.start('private/repo')
        self.assertEqual(caught.exception.status, 409)
        self.assertIn('project pool', str(caught.exception))

    def test_a_missing_launcher_is_reported_as_unavailable(self):
        with self.assertRaises(run_now.StartError) as caught:
            run_now.start(self.root, self.config, 'owner/project',
                          t4p=Path('/missing/t4p'), runner=lambda *a, **k: None)
        self.assertEqual(caught.exception.status, 503)

    def test_a_systemd_failure_is_reported_as_unavailable(self):
        def failing(command, **kwargs):
            return SimpleNamespace(returncode=1, stdout='', stderr='Unit exists')
        with self.assertRaises(run_now.StartError) as caught:
            run_now.start(self.root, self.config, 'owner/project',
                          t4p=self.t4p, runner=failing)
        self.assertEqual(caught.exception.status, 503)
        self.assertIn('Unit exists', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
