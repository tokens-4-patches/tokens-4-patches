import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
from schedule_config import DEFAULTS, load, normalize, save


class ScheduleConfigTest(unittest.TestCase):
    def test_defaults_keep_the_scanner_idle_in_preview_mode(self):
        self.assertFalse(DEFAULTS['enabled'])
        self.assertFalse(DEFAULTS['submit_advisories'])
        self.assertTrue(DEFAULTS['advisory_dry_run'])
        self.assertEqual((DEFAULTS['advisory_min_severity'], DEFAULTS['advisory_min_confidence']),
                         ('medium', 'high'))
        self.assertEqual(normalize(None), DEFAULTS)
        relaxed = normalize({'phases': '5,1 1', 'enabled': 'yes', 'interval_minutes': '45'})
        self.assertEqual(relaxed, {**DEFAULTS, 'phases': '1 5', 'enabled': True, 'interval_minutes': 45})

    def test_invalid_values_fall_back_when_read_and_are_rejected_when_saved(self):
        relaxed = normalize({'phases': '1 7', 'jobs': 99, 'advisory_mode': 'other', 'interval_minutes': True})
        self.assertEqual((relaxed['phases'], relaxed['jobs'], relaxed['advisory_mode'], relaxed['interval_minutes']),
                         ('1 2 3 4', 1, 'report', 360))
        for field, value in (('phases', '1 7'), ('phases', ''), ('jobs', 0), ('enabled', 'maybe'), ('interval_minutes', 'soon'),
                            ('advisory_mode', 'other'), ('max_advisories_per_cycle', 11), ('submit_advisories', 1),
                            ('advisory_min_severity', 'severe'), ('advisory_min_confidence', 'certain')):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                normalize({field: value}, strict=True)

    def test_save_round_trips_and_the_runner_output_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config/schedule.json'
            saved = save(path, {'enabled': 'true', 'phases': ['4', '3', '3'], 'submit_advisories': True})
            self.assertEqual((saved['enabled'], saved['phases'], saved['advisory_dry_run']), (True, '3 4', True))
            self.assertEqual(json.loads(path.read_text()), saved)
            self.assertEqual(load(path), saved)
            with self.assertRaises(ValueError):
                save(path, {'jobs': 0})
            self.assertEqual(load(path), saved)
            output = shlex.split(subprocess.run([sys.executable, str(SCRIPTS / 'schedule_config.py'), '--config', str(path), 'sh'],
                                               capture_output=True, text=True, check=True).stdout)
            self.assertIn('enabled=true', output)
            self.assertIn('phases=3 4', output)
            self.assertIn('advisory_dry_run=true', output)
            self.assertIn('interval_minutes=360', output)

    def test_command_line_assignment_saves_before_showing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'schedule.json'
            result = subprocess.run([sys.executable, str(SCRIPTS / 'schedule_config.py'), '--config', str(path), 'json',
                                     'enabled=false', 'interval_minutes=90'], capture_output=True, text=True, check=True)
            saved = json.loads(result.stdout)
            self.assertEqual((saved['enabled'], saved['interval_minutes']), (False, 90))
            self.assertEqual(load(path), saved)
            rejected = subprocess.run([sys.executable, str(SCRIPTS / 'schedule_config.py'), '--config', str(path), 'json',
                                       'interval_minutes=1'], capture_output=True, text=True)
            self.assertEqual(rejected.returncode, 1)
            self.assertEqual(load(path), saved)


if __name__ == '__main__':
    unittest.main()
