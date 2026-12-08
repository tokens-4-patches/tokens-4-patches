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
        set_setting(self.config, None, 'phase_model', {'phase': '3', 'model': 'zai-coding-plan/glm-5.4'})
        view = profile(self.config)
        self.assertEqual(view['phases'], ['1', '3', '6'])
        self.assertEqual(view['models'], {'3': ['zai-coding-plan/glm-5.4'], '6': ['openrouter/vendor/report']})
        self.assertEqual((view['base'], view['base_saved']), ('openrouter/vendor/base', 'openrouter/vendor/base'))   # the older file
        self.assertEqual(view['base_models'], ['openrouter/vendor/base'])
        self.assertEqual(view['base_default'], 'openrouter/deepseek/deepseek-v4.1-flash-1017')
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
        self.assertEqual(target['phases'], ['1', '3', '6'])
        self.assertTrue(target['excluded'])
        set_setting(self.config, repo, 'inherit_reporting', True)
        target = profile(self.config)['targets'][repo]
        self.assertIsNone(target['phases'])
        # Autosubmit is managed from the project table, so resetting phases keeps it.
        self.assertTrue(target['excluded'])
        self.assertEqual(target['models'], {'3':['openrouter/vendor/reviewer'],'6':['openrouter/vendor/report']})
        set_setting(self.config, repo, 'report_model', '')
        self.assertEqual(profile(self.config)['targets'][repo]['models'], {'3':['openrouter/vendor/reviewer']})
        for target_repo in ('removed/repo', '../invalid'):
            with self.assertRaises(ValueError):
                set_setting(self.config, target_repo, 'report_model', 'vendor/report')

    def test_corrupt_override_is_not_overwritten(self):
        path = self.config / 'scan-overrides.json'
        path.write_text('broken')
        with self.assertRaises(ValueError):
            set_setting(self.config, 'sample/repo', 'report_enabled', False)
        self.assertEqual(path.read_text(), 'broken')

    def test_phase_selection_and_models_are_editable_at_both_levels(self):
        repo = 'sample/repo'
        for field, value in (('phase_enabled', {'phase': '4', 'enabled': True}), ('phase_enabled', {'phase': '1', 'enabled': False}),
                             ('phase_model', {'phase': '2', 'model': 'openrouter/vendor/auditor'})):
            set_setting(self.config, None, field, value)
        view = profile(self.config)
        self.assertEqual((view['phases'], view['models']), (['3', '4'], {'2': ['openrouter/vendor/auditor']}))
        set_setting(self.config, repo, 'phase_enabled', {'phase': '5', 'enabled': True})
        set_setting(self.config, repo, 'phase_model', {'phase': '3', 'model': ''})
        target = profile(self.config)['targets'][repo]
        self.assertEqual((target['phases'], target['models']), (['3', '4', '5'], {}))
        # A later global change leaves an explicit target selection alone.
        set_setting(self.config, None, 'phase_enabled', {'phase': '3', 'enabled': False})
        view = profile(self.config)
        self.assertEqual((view['phases'], view['targets'][repo]['phases']), (['4'], ['3', '4', '5']))
        self.assertEqual(json.loads((self.config / 'scan-overrides.json').read_text())['global_phase_models'], {'2': ['openrouter/vendor/auditor']})

    def test_phase_selections_are_always_sorted(self):
        # A selection saved by the old append behavior is read in phase order.
        self.schedule.write_text(json.dumps({'phases': '1 3 4 5 6 2'}))
        self.assertEqual(profile(self.config)['phases'], ['1', '2', '3', '4', '5', '6'])
        # Unchecking and checking a phase again must not move it to the end.
        set_setting(self.config, None, 'phase_enabled', {'phase': '2', 'enabled': False})
        set_setting(self.config, None, 'phase_enabled', {'phase': '2', 'enabled': True})
        self.assertEqual(profile(self.config)['phases'], ['1', '2', '3', '4', '5', '6'])
        self.assertEqual(json.loads(self.schedule.read_text())['phases'], '1 2 3 4 5 6')
        for enabled in (False, True):
            set_setting(self.config, 'sample/repo', 'phase_enabled', {'phase': '2', 'enabled': enabled})
        target = profile(self.config)['targets']['sample/repo']
        self.assertEqual(target['phases'], ['1', '2', '3', '4', '5', '6'])
        saved = json.loads((self.config / 'scan-overrides.json').read_text())
        self.assertEqual(saved['targets']['sample/repo']['phases'], '1 2 3 4 5 6')

    def test_a_phase_model_can_be_an_ordered_chain(self):
        set_setting(self.config, None, 'phase_model', {'phase': '2', 'models': ['vendor/one', 'zai-coding-plan/glm-5.4']})
        self.assertEqual(profile(self.config)['models'], {'2': ['openrouter/vendor/one', 'zai-coding-plan/glm-5.4']})
        set_setting(self.config, 'sample/repo', 'phase_model', {'phase': '2', 'model': 'vendor/two'})
        self.assertEqual(profile(self.config)['targets']['sample/repo']['models'], {'2': ['openrouter/vendor/two']})

    def test_default_scan_model_reports_the_saved_model_and_the_built_in_default(self):
        built_in = 'openrouter/deepseek/deepseek-v4.1-flash-1017'
        (self.config / 'openrouter.model').unlink()
        view = profile(self.config)
        self.assertEqual((view['base'], view['base_saved'], view['base_default']), (built_in, '', built_in))
        # The older file is read until the default scan model is first saved.
        (self.config / 'openrouter.model').write_text('vendor/older\n')
        self.assertEqual((profile(self.config)['base'], profile(self.config)['base_saved']),
                         ('openrouter/vendor/older', 'openrouter/vendor/older'))
        model_file = self.config / 'model.txt'
        model_file.write_text('zai-coding-plan/glm-5.4\n')
        self.assertEqual((profile(self.config)['base'], profile(self.config)['base_saved']),
                         ('zai-coding-plan/glm-5.4', 'zai-coding-plan/glm-5.4'))
        model_file.write_text('\n')   # an empty file means the built-in default
        self.assertEqual((profile(self.config)['base'], profile(self.config)['base_saved']), (built_in, ''))

    def test_rejected_changes_leave_the_saved_files_untouched(self):
        set_setting(self.config, None, 'phase_enabled', {'phase': '3', 'enabled': False})
        before = self.schedule.read_text()
        invalid = (('phase_enabled', {'phase': '1', 'enabled': False}), ('phase_enabled', {'phase': '1', 'enabled': 'true'}),
                   ('phase_enabled', {'phase': '1', 'selected': True}), ('phase_model', {'phase': '1', 'model': 'bad model'}),
                   ('phase_model', {'phase': '1', 'model': 'just-a-model'}), ('phase_model', {'phase': '1', 'model': 'unknown/vendor/model'}),
                   ('phase_model', {'phase': '7', 'model': 'vendor/x'}), ('phase_model', {'phase': '1', 'model': 4}),
                   ('enabled', 'yes'), ('interval_minutes', 4), ('interval_minutes', True),
                   ('jobs', 0), ('jobs', 9), ('jobs', True), ('inherit_reporting', True))
        for field, value in invalid:
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                set_setting(self.config, None, field, value)
        for field in ('enabled', 'interval_minutes', 'advisory_mode'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                set_setting(self.config, 'sample/repo', field, True)
        self.assertEqual(self.schedule.read_text(), before)
        self.assertFalse((self.config / 'scan-overrides.json').exists())

    def test_scheduler_settings_and_a_schedule_the_runner_rejects(self):
        set_setting(self.config, None, 'enabled', True)
        set_setting(self.config, None, 'interval_minutes', 1440)
        set_setting(self.config, None, 'jobs', 4)
        self.assertEqual(profile(self.config)['run'], {'enabled': True, 'interval_minutes': 1440, 'jobs': 4})
        self.assertFalse(json.loads(self.schedule.read_text())['advisory_dry_run'])
        schedule = json.loads(self.schedule.read_text())
        schedule['jobs'] = 0
        self.schedule.write_text(json.dumps(schedule))
        with self.assertRaises(ValueError):
            set_setting(self.config, None, 'phase_enabled', {'phase': '2', 'enabled': True})
        self.assertEqual(json.loads(self.schedule.read_text()), schedule)
