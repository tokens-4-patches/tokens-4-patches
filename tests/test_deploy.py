import fcntl
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


INSTALLER = Path(__file__).resolve().parents[1] / 'bootstrap/install.sh'


@unittest.skipIf(os.geteuid() == 0, 'the per-user installer does not run as root')
class DeployTest(unittest.TestCase):
    def test_no_service_install_and_repeat_from_another_directory(self):
        with tempfile.TemporaryDirectory() as home:
            env = {**os.environ, 'HOME': home}
            destination = Path(home, '.local/share/tokens-4-patches')
            runtime = destination / 'runtime/opencode'
            runtime.parent.mkdir(parents=True)
            runtime.write_text('#!/bin/sh\necho 1.19.6\n')
            runtime.chmod(0o700)
            options = ['--prebuilt', '--no-service']
            launcher = Path(home, '.local/bin/t4p')
            for command in (['bash', INSTALLER], [launcher, 'deploy']):
                result = subprocess.run([*command, *options], env=env, cwd=home, text=True,
                                        capture_output=True, check=True)
                self.assertIn('Services and Tailscale skipped', result.stdout)
                self.assertTrue((destination / 'web/ui.js').is_file())
                self.assertTrue((destination / 'web/t4p.png').is_file())
                self.assertTrue((destination / 'scripts/scan_loop.sh').is_file())
                # The scanner loop runs the runner scripts directly.
                for script in ('scan_loop.sh', 'scan_cycle.sh', 'scan_target.sh'):
                    self.assertTrue(os.access(destination / 'scripts' / script, os.X_OK), script)
            with (destination / '.deploy.lock').open('a') as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                result = subprocess.run([launcher, 'deploy', *options], env=env, cwd=home,
                                        text=True, capture_output=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Another deployment is running', result.stderr)
