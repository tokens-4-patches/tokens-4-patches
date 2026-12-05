import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from report_stages import profile, set_setting


class ReportStagesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name)
        (self.config / 'repos.txt').write_text('sample/repo\n')
        self.schedule = self.config / 'schedule.json'
        self.schedule.write_text(json.dumps({'enabled': False, 'phases': '3,1', 'jobs': 2, 'advisory_dry_run': False}))
        (self.config / 'openrouter.model').write_text('vendor/base\n')

    def test_global_reporting_only_changes_reporting_fields(self):
        set_setting(self.config, None, 'report_enabled', True)
        set_setting(self.config, None, 'submit_advisories', True)
        set_setting(self.config, None, 'report_model', 'vendor/report')
        view = profile(self.config)
        self.assertEqual(view['phases'], ['3', '1', '6'])
        self.assertEqual(view['models'], {'6':'vendor/report'})
        self.assertEqual(view['base'], 'vendor/base')
        self.assertTrue(view['submission']['advisory_dry_run'])
        self.assertEqual(json.loads(self.schedule.read_text())['jobs'], 2)
        self.assertFalse(json.loads(self.schedule.read_text())['enabled'])
        with self.assertRaises(ValueError):
            set_setting(self.config, None, 'phases', '1')

    def test_override_survives_independent_selection_model_edits_and_reset(self):
        repo = 'sample/repo'
        path = self.config / 'scan-overrides.json'
        path.write_text(json.dumps({'targets': {repo: {'phase_models': {'3':'vendor/reviewer'}}}}))
        for field, value in [('report_model','vendor/report'), ('report_enabled',True), ('submit_advisories',False)]:
            set_setting(self.config, repo, field, value)
        target = profile(self.config)['targets'][repo]
        self.assertEqual(target['phases'], ['3', '1', '6'])
        self.assertTrue(target['excluded'])
        set_setting(self.config, repo, 'inherit_reporting', True)
        target = profile(self.config)['targets'][repo]
        self.assertIsNone(target['phases'])
        self.assertFalse(target['excluded'])
        self.assertEqual(target['models'], {'3':'vendor/reviewer','6':'vendor/report'})
        set_setting(self.config, repo, 'report_model', '')
        self.assertEqual(profile(self.config)['targets'][repo]['models'], {'3':'vendor/reviewer'})
        for target_repo in ('removed/repo', '../invalid'):
            with self.assertRaises(ValueError):
                set_setting(self.config, target_repo, 'report_model', 'vendor/report')

    def test_corrupt_override_is_not_overwritten(self):
        path = self.config / 'scan-overrides.json'
        path.write_text('broken')
        with self.assertRaises(ValueError):
            set_setting(self.config, 'sample/repo', 'report_enabled', False)
        self.assertEqual(path.read_text(), 'broken')
