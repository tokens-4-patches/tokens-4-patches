import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import scan_config


class ScanConfigTest(unittest.TestCase):
    def test_resolve_merges_models_and_applies_the_target_selection(self):
        # A bare slug is an OpenRouter model; a saved model is always provider-qualified.
        data = {'global_phase_models': {'2': 'vendor/global', '4': 'zai-coding-plan/glm-5.4'},
                'targets': {'acme/web': {'phases': '3 1', 'phase_models': {'2': 'vendor/target', '5': 'openrouter/vendor/x',
                                                                           '6': 'openrouter/vendor/report:free'},
                                         'exclude_from_auto_submit': True}}}
        resolved = scan_config.resolve(data, 'acme/web', '1 2 3 4')
        self.assertEqual(resolved, {'phases': '1 3', 'phase_models': {
            '2': ['openrouter/vendor/target'], '4': ['zai-coding-plan/glm-5.4'], '5': ['openrouter/vendor/x'],
            '6': ['openrouter/vendor/report:free']}})
        self.assertEqual(scan_config.resolve(data, 'acme/web', '1 2 3 4', use_target_phases=False)['phases'], '1 2 3 4')
        other = scan_config.resolve(data, 'acme/other', '1 2 3')
        self.assertEqual((other['phases'], other['phase_models']),
                         ('1 2 3', {'2': ['openrouter/vendor/global'], '4': ['zai-coding-plan/glm-5.4']}))
        self.assertEqual(scan_config.normalize(data)['targets']['acme/web']['exclude_from_auto_submit'], True)

    def test_a_phase_can_hold_an_ordered_chain(self):
        data = {'global_phase_models': {'2': ['vendor/one', 'vendor/two', 'vendor/one'],
                                        '3': 'zai-coding-plan/glm-5.4'}}
        normalized = scan_config.normalize(data)
        self.assertEqual(normalized['global_phase_models'],
                         {'2': ['openrouter/vendor/one', 'openrouter/vendor/two'],
                          '3': ['zai-coding-plan/glm-5.4']})
        self.assertEqual(scan_config.shell(scan_config.resolve(data, 'acme/web', '2')),
                         "phases=2 phase_models[2]='openrouter/vendor/one openrouter/vendor/two' phase_models[3]=zai-coding-plan/glm-5.4")

    def test_invalid_overrides_are_rejected_and_a_missing_file_is_empty(self):
        invalid = ({'global_phase_models': {'7': 'vendor/x'}}, {'global_phase_models': {'2': 'not a model'}},
                   {'global_phase_models': {'2': 'just-a-model'}}, {'global_phase_models': {'2': 'unknown/vendor/model'}},
                   {'global_phase_models': {'2': 'zai-coding-plan/a b'}}, {'global_phase_models': []},
                   {'targets': {'Bad Slug': {}}}, {'targets': {'acme/web': {'phases': '1 9'}}},
                   {'targets': {'acme/web': {'exclude_from_auto_submit': 'yes'}}}, {'targets': []}, [])
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                scan_config.normalize(value)
        self.assertEqual(scan_config.normalize({}), {'global_phase_models': {}, 'targets': {}})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / scan_config.FILENAME
            self.assertEqual(scan_config.default_path(Path(directory) / 'repos.txt'), path)
            self.assertEqual(scan_config.load(path)['targets'], {})
            path.write_text('broken')
            with self.assertRaises(ValueError):
                scan_config.load(path)

    def test_runner_output_is_quoted_and_matches_the_json_form(self):
        self.assertEqual(scan_config.shell({'phases': '1 2', 'phase_models': {'3': 'openrouter/vendor/model'}}),
                         "phases='1 2' phase_models[3]=openrouter/vendor/model")
        self.assertEqual(scan_config.shell({'phases': '6', 'phase_models': {'2': 'zai-coding-plan/glm-5.4'}}),
                         "phases=6 phase_models[2]=zai-coding-plan/glm-5.4")
        self.assertEqual(scan_config.shell({'phases': '6', 'phase_models': {}}), 'phases=6')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / scan_config.FILENAME
            path.write_text('{"global_phase_models":{"2":"vendor/auditor","3":"zai-coding-plan/glm-5.4"}}')
            command = [sys.executable, str(SCRIPTS / 'scan_config.py'), '--config', str(path), '--repo', 'acme/web', '--phases', '1 2']
            shown = subprocess.run([*command, '--sh'], capture_output=True, text=True, check=True).stdout
            # The runner receives what the JSON form saves.
            saved = json.loads(subprocess.run(command, capture_output=True, text=True, check=True).stdout)
            self.assertEqual(shown.strip(), "phases='1 2' phase_models[2]=openrouter/vendor/auditor phase_models[3]=zai-coding-plan/glm-5.4")
            self.assertEqual(saved, {'phases': '1 2', 'phase_models': {'2': ['openrouter/vendor/auditor'], '3': ['zai-coding-plan/glm-5.4']}})
            rejected = subprocess.run([*command, '--sh', '--repo', 'not a repo'], capture_output=True, text=True)
            self.assertEqual(rejected.returncode, 1)


if __name__ == '__main__':
    unittest.main()
