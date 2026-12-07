import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import sandbox_isolation
from sandbox_bootstrap_patch import patch


class SandboxIsolationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name) / 'runs/acme-web'
        self.work.mkdir(parents=True)
        self.sandbox = self.work / 'sandbox'

    def compose(self, ports, service='app'):
        self.sandbox.mkdir(exist_ok=True)
        (self.sandbox / 'docker-compose.yml').write_text(
            'services:\n'
            f'  {service}:\n'
            '    build:\n'
            '      context: .\n'
            '    ports:\n'
            f'      - "{ports}"\n')

    def test_project_names_are_docker_safe_and_short(self):
        self.assertEqual(sandbox_isolation.project_name('acme/web'), 'codecome-acme-web')
        self.assertEqual(sandbox_isolation.project_name('Owner/Repo.js'), 'codecome-owner-repo-js')
        name = sandbox_isolation.project_name('a' * 100 + '/' + 'b' * 100)
        self.assertTrue(name.startswith('codecome-'))
        self.assertLessEqual(len(name), 63)
        self.assertRegex(name, r'^[a-z0-9][a-z0-9_-]*$')

    def test_short_port_syntax_is_grouped_by_service(self):
        text = (
            'services:\n'
            '  app:\n'
            '    ports:\n'
            '      - "127.0.0.1:3000:3000"\n'
            '      - "5432"\n'
            '  db:\n'
            '    image: postgres\n'
            '    ports:\n'
            '      - "5432:5432"\n')
        self.assertEqual(sandbox_isolation.ports(text), [
            {'service': 'app', 'host': 3000, 'container': 3000, 'protocol': 'tcp'},
            {'service': 'app', 'host': None, 'container': 5432, 'protocol': 'tcp'},
            {'service': 'db', 'host': 5432, 'container': 5432, 'protocol': 'tcp'},
        ])

    def test_a_new_sandbox_gets_a_free_port_and_no_premature_env_file(self):
        values = sandbox_isolation.prepare(self.work, 'acme/web', port=25001, new_run=True)
        self.assertEqual(values, {'T4P_SANDBOX_MODE': 'generated',
                                  'T4P_SANDBOX_PROJECT': 'codecome-acme-web',
                                  'T4P_SANDBOX_APP_PORT': 25001,
                                  'T4P_SANDBOX_LOCK_PORT': 25001})
        self.assertFalse((self.sandbox / '.env').exists())
        state = json.loads((self.work / 'sandbox-isolation.json').read_text())
        self.assertEqual((state['mode'], state['port']), ('generated', 25001))

        # Once the agent has created a sandbox with that exact port, the run
        # keeps owning APP_PORT.
        self.compose('25001:25001')
        values = sandbox_isolation.prepare(self.work, 'acme/web')
        self.assertEqual(values['T4P_SANDBOX_MODE'], 'generated')
        self.assertEqual((self.sandbox / '.env').read_text().splitlines(),
                         ['COMPOSE_PROJECT_NAME=codecome-acme-web', 'APP_PORT=25001'])

    def test_an_existing_sandbox_keeps_its_port_and_only_gets_a_project_name(self):
        self.compose('3000:3000')
        values = sandbox_isolation.prepare(self.work, 'acme/web', port=25002, new_run=True)
        self.assertEqual(values, {'T4P_SANDBOX_MODE': 'existing',
                                  'T4P_SANDBOX_PROJECT': 'codecome-acme-web',
                                  'T4P_SANDBOX_APP_PORT': 3000,
                                  'T4P_SANDBOX_LOCK_PORT': 3000})
        self.assertEqual((self.sandbox / '.env').read_text().splitlines(),
                         ['COMPOSE_PROJECT_NAME=codecome-acme-web'])
        self.assertEqual((self.sandbox / 'docker-compose.yml').read_text(),
                         'services:\n  app:\n    build:\n      context: .\n    ports:\n      - "3000:3000"\n')

    def test_a_generated_sandbox_keeps_owning_its_port_on_resume(self):
        sandbox_isolation.prepare(self.work, 'acme/web', port=25004, new_run=True)
        self.compose('25004:25004')
        sandbox_isolation.prepare(self.work, 'acme/web')
        values = sandbox_isolation.prepare(self.work, 'acme/web', new_run=True)
        self.assertEqual(values, {'T4P_SANDBOX_MODE': 'generated',
                                  'T4P_SANDBOX_PROJECT': 'codecome-acme-web',
                                  'T4P_SANDBOX_APP_PORT': 25004,
                                  'T4P_SANDBOX_LOCK_PORT': 25004})
        self.assertIn('APP_PORT=25004', (self.sandbox / '.env').read_text())

    def test_a_generated_sandbox_with_another_consistent_port_is_adopted(self):
        sandbox_isolation.prepare(self.work, 'acme/web', port=25003, new_run=True)
        self.compose('18080:8080')
        values = sandbox_isolation.prepare(self.work, 'acme/web')
        self.assertEqual(values, {'T4P_SANDBOX_MODE': 'existing',
                                  'T4P_SANDBOX_PROJECT': 'codecome-acme-web',
                                  'T4P_SANDBOX_APP_PORT': 18080,
                                  'T4P_SANDBOX_LOCK_PORT': 18080})

    def test_the_bootstrap_patch_defaults_both_markers_only_once(self):
        script = self.work / 'sandbox-bootstrap.py'
        script.write_text(
            'import os\n'
            'def _docker_compose_project_name() -> str:\n'
            '    return "codecome-sandbox"\n'
            'def apply(args):\n'
            '    markers = parse_var_args(args.var)\n'
            '    return markers\n')
        self.assertEqual(patch(script), 'patched')
        text = script.read_text()
        self.assertIn('T4P_SANDBOX_APP_PORT', text)
        self.assertIn('T4P_SANDBOX_PROJECT', text)
        compile(text, str(script), 'exec')
        self.assertEqual(patch(script), 'unchanged')
        self.assertEqual(text, script.read_text())


if __name__ == '__main__':
    unittest.main()
