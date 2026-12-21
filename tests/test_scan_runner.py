import fcntl
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
MAKE = '''#!/bin/sh
set -e
printf '%s\\t%s\\n' "${CODECOME_MODEL:-}" "$*" >> "$MAKE_LOG"
if [ -n "${SANDBOX_LOG:-}" ]; then
  printf '%s\\t%s\\n' "${COMPOSE_PROJECT_NAME:-}" "${APP_PORT:-}" >> "$SANDBOX_LOG"
fi
for target in "$@"; do
  if [ "$target" = init ]; then
    mkdir -p .venv/bin .tools/codeql/linux64/current
    printf '#!/bin/sh\\n' > .venv/bin/python3
    chmod +x .venv/bin/python3
    printf '#!/bin/sh\\n' > .tools/codeql/linux64/current/codeql
    chmod +x .tools/codeql/linux64/current/codeql
  fi
done
'''
UNSET = ('OPENCODE_V1_BIN', 'CODECOME_MODEL', 'CODECOME_URL', 'T4P_SCAN_CONFIG_FILE', 'T4P_USE_TARGET_PHASES', 'JOBS',
         'PHASES', 'T4P_CYCLE_QUEUE_FILE', 'NOTIFY_SOCKET')


def git(*args):
    subprocess.run(['git', '-c', 'user.name=test', '-c', 'user.email=test@example.invalid', '-c', 'init.defaultBranch=main',
                   *args], check=True, capture_output=True)


def commits(*args):
    work = Path(args[0])
    git('-C', str(work), 'add', '.')
    git('-C', str(work), 'commit', '-m', 'fixture')
    git('-C', str(work), 'push', args[1], 'HEAD')


class ScanRunnerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / 'data'
        self.root.mkdir()
        (self.root / 'config').mkdir()
        bin_dir = self.home / 'bin'
        bin_dir.mkdir()
        self.log = self.home / 'make.log'
        (bin_dir / 'make').write_text(MAKE)
        (bin_dir / 'docker').write_text('#!/bin/sh\nexit "${FAKE_DOCKER_EXIT:-0}"\n')
        for name in ('make', 'docker'):
            (bin_dir / name).chmod(0o755)
        # A harness checkout whose origin, like the target repositories, is local.
        upstream = self.home / 'codecome-upstream'
        git('init', '--bare', str(upstream))
        seed = self.home / 'codecome-seed'
        git('init', str(seed))
        (seed / 'opencode.json').write_text('{"model": "openrouter/vendor/x"}\n')
        (seed / 'Makefile').write_text('all:\n\t@true\n')
        (seed / '.opencode/agents').mkdir(parents=True)
        (seed / '.opencode/agents/exploiter.md').write_text('fixture\n')
        commits(str(seed), str(upstream))
        git('clone', '--quiet', str(upstream), str(self.home / 'codecome'))
        self.github = self.home / 'github'
        for slug in ('acme/web', 'acme/api'):
            repo = self.github / f'{slug}.git'
            repo.parent.mkdir(parents=True, exist_ok=True)
            git('init', '--bare', str(repo))
            work = self.home / 'seed' / slug.replace('/', '-')
            git('init', str(work))
            (work / 'README.md').write_text(f'# {slug}\n')
            commits(str(work), str(repo))

    def env(self, **extra):
        values = {**os.environ, 'HOME': str(self.home), 'T4P_DATA_ROOT': str(self.root), 'CODECOME_DIR': str(self.home / 'codecome'),
                  'T4P_GITHUB_URL': str(self.github), 'PATH': f'{self.home / "bin"}:{os.environ["PATH"]}',
                  'MAKE_LOG': str(self.log), 'OPENROUTER_API_KEY': 'fixture-key'}
        for name in UNSET:
            values.pop(name, None)
        return {**values, **extra}

    def run_script(self, script, *args, **extra):
        return subprocess.run(['bash', str(SCRIPTS / script), *args], env=self.env(**extra), capture_output=True,
                              text=True, timeout=90)

    def targets(self):
        return [line.split('\t')[1] for line in self.log.read_text().splitlines()]

    def wait_for(self, condition, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if condition():
                    return
            except (OSError, ValueError, KeyError):
                pass
            time.sleep(0.1)
        self.fail('the scheduler did not reach the expected state in time')

    def state(self):
        return json.loads((self.root / 'state/loop.json').read_text())

    def test_prepare_only_builds_a_workspace_without_running_a_phase(self):
        result = self.run_script('scan_target.sh', 'acme/web', '1 3', '--prepare-only')
        self.assertEqual(result.returncode, 0, result.stderr)
        work = self.root / 'runs/acme-web'
        self.assertEqual((work / 'src/README.md').read_text(), '# acme/web\n')
        meta = json.loads((work / 'meta.json').read_text())
        self.assertEqual(meta['repo'], 'acme/web')
        self.assertEqual(meta['commit'], subprocess.check_output(
            ['git', '-C', str(self.root / 'targets/acme-web'), 'rev-parse', 'HEAD'], text=True).strip())
        self.assertTrue((work / 'Makefile').is_file() and (work / '.opencode/agents/exploiter.md').is_file())
        self.assertFalse((work / 'itemdb').exists())
        self.assertEqual(self.targets(), ['init'])
        self.assertIn('no phase was run', result.stderr)
        self.assertIn('"state":"running"', (work / 'events.jsonl').read_text())
        self.assertTrue((self.root / 'state/opencode-configs').is_dir())

    def test_declared_relations_are_materialized_as_read_only_context(self):
        (self.root / 'config/relations.json').write_text(json.dumps({'edges': [{
            'from': 'acme/web', 'to': 'acme/api', 'kind': 'runtime-backend',
            'direction': 'outbound', 'validation': 'static',
        }]}))
        result = self.run_script('scan_target.sh', 'acme/web', '1', '--prepare-only')
        self.assertEqual(result.returncode, 0, result.stderr)
        work = self.root / 'runs/acme-web'
        self.assertEqual((work / 'context/acme/api/README.md').read_text(), '# acme/api\n')
        self.assertTrue((work / 'itemdb/notes/related-repositories.md').is_file())
        meta = json.loads((work / 'meta.json').read_text())
        self.assertEqual([item['repo'] for item in meta['related']], ['acme/api'])
        self.assertEqual(meta['related'][0]['kind'], 'runtime-backend')
        self.assertEqual(meta['related'][0]['commit'], subprocess.check_output(
            ['git', '-C', str(self.root / 'state/context-clones/acme-api'), 'rev-parse', 'HEAD'],
            text=True).strip())

    def test_a_fresh_workspace_gets_an_isolated_project_and_port(self):
        sandbox_log = self.home / 'sandbox.log'
        result = self.run_script('scan_target.sh', 'acme/web', '1',
                                 T4P_SANDBOX_PORT='25010', SANDBOX_LOG=str(sandbox_log))
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [line.split('\t') for line in sandbox_log.read_text().splitlines()]
        self.assertTrue(lines)
        self.assertEqual({line[0] for line in lines}, {'codecome-acme-web'})
        self.assertEqual({line[1] for line in lines}, {'25010'})
        state = json.loads((self.root / 'runs/acme-web/sandbox-isolation.json').read_text())
        self.assertEqual((state['mode'], state['port'], state['project']),
                         ('generated', 25010, 'codecome-acme-web'))
        self.assertFalse((self.root / 'runs/acme-web/sandbox/.env').exists())

    def test_an_existing_sandbox_keeps_its_port_and_gets_an_isolated_project(self):
        work = self.root / 'runs/acme-web'
        (work / 'sandbox').mkdir(parents=True)
        compose = work / 'sandbox/docker-compose.yml'
        compose.write_text('services:\n  app:\n    image: fixture\n    ports:\n      - "3000:3000"\n')
        sandbox_log = self.home / 'sandbox.log'
        result = self.run_script('scan_target.sh', 'acme/web', '1', '--prepare-only',
                                 SANDBOX_LOG=str(sandbox_log))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sandbox_log.read_text().splitlines(), ['codecome-acme-web\t'])
        self.assertEqual(compose.read_text(),
                         'services:\n  app:\n    image: fixture\n    ports:\n      - "3000:3000"\n')
        self.assertEqual((work / 'sandbox/.env').read_text().splitlines(),
                         ['COMPOSE_PROJECT_NAME=codecome-acme-web'])
        state = json.loads((work / 'sandbox-isolation.json').read_text())
        self.assertEqual((state['mode'], state['port']), ('existing', 3000))

    def test_root_owned_snapshot_is_cleared_through_the_compose_service(self):
        work = self.root / 'runs/acme-web'
        (work / 'src').mkdir(parents=True)
        (work / 'src/root-owned').write_text('left by the sandbox\n')
        (work / 'sandbox').mkdir()
        (work / 'sandbox/docker-compose.yml').write_text(
            'services:\n  acme-sandbox:\n    image: fixture\n')
        # Simulate sandbox ownership: the runner cannot remove src itself.
        (self.home / 'bin/rm').write_text(
            '#!/bin/sh\n'
            f'case "$*" in *"{work}/src"*) exit 1 ;; esac\n'
            'exec /bin/rm "$@"\n')
        (self.home / 'bin/rm').chmod(0o755)
        docker_log = self.home / 'docker.log'
        (self.home / 'bin/docker').write_text(
            '#!/bin/sh\n'
            f'printf "%s\\n" "$*" >> "{docker_log}"\n'
            'if [ "$1 $2 $3" = "compose config --services" ]; then\n'
            '  printf "acme-sandbox\\n"\n'
            '  exit 0\n'
            'fi\n'
            'if [ "$1 $2" = "compose run" ]; then\n'
            f'  /bin/rm -rf "{work}/src"\n'
            'fi\n'
            'exit 0\n')
        (self.home / 'bin/docker').chmod(0o755)
        # Generated caches in the workspace are not part of the harness.
        for cache in ('.pnpm-store', '.cache', '.pytest_cache'):
            (work / cache).mkdir()
            (work / cache / 'marker').write_text('cache\n')

        result = self.run_script('scan_target.sh', 'acme/web', '1', '--prepare-only')

        self.assertEqual(result.returncode, 0, result.stderr)
        calls = docker_log.read_text()
        self.assertIn('compose config --services', calls)
        self.assertIn('compose run --rm --no-deps --entrypoint sh acme-sandbox', calls)
        self.assertNotIn(' sh app ', calls)
        self.assertEqual((work / 'src/README.md').read_text(), '# acme/web\n')
        for cache in ('.pnpm-store', '.cache', '.pytest_cache'):
            self.assertTrue((work / cache / 'marker').is_file())

    def test_saved_selection_and_models_reach_the_phases(self):
        (self.root / 'config/scan-overrides.json').write_text(json.dumps(
            {'global_phase_models': {'1': 'vendor/global'},
             'targets': {'acme/web': {'phases': '2 6', 'phase_models': {'2': 'openrouter/vendor/target'}}}}))
        result = self.run_script('scan_target.sh', 'acme/web', '1', T4P_USE_TARGET_PHASES='1')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [line.split('\t') for line in self.log.read_text().splitlines()]
        self.assertEqual(calls[1:], [['openrouter/vendor/target', 'phase-2'],
                                     ['openrouter/deepseek/deepseek-v4.1-flash-1017', 'phase-6']])
        # An explicit request keeps its phases and still takes the saved models.
        self.log.write_text('')
        result = self.run_script('scan_target.sh', 'acme/web', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([line.split('\t') for line in self.log.read_text().splitlines()], [['openrouter/vendor/global', 'phase-1']])

    def test_a_phase_chain_falls_back_only_on_a_provider_limit(self):
        (self.root / 'config/scan-overrides.json').write_text(json.dumps(
            {'global_phase_models': {'1': ['vendor/limit', 'vendor/ok']}}))
        make = self.home / 'bin/make'
        make.write_text(MAKE + """
case "$1" in
  phase-1)
    if [ "${CODECOME_MODEL:-}" = "openrouter/vendor/limit" ]; then
      mkdir -p tmp
      if [ "${FAIL_KIND:-limit}" = "limit" ]; then
        printf '%s\\n' '{"type":"session.error","properties":{"error":{"data":{"statusCode":429,"message":"Usage limit reached"}}}}' > "tmp/last-phase-1-$(date +%s%N).jsonl"
      else
        printf '%s\\n' '{"type":"session.error","properties":{"error":{"data":{"statusCode":500,"message":"tool failed"}}}}' > "tmp/last-phase-1-$(date +%s%N).jsonl"
      fi
      exit 2
    fi
    ;;
esac
exit 0
""")
        make.chmod(0o755)

        result = self.run_script('scan_target.sh', 'acme/web', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [line.split('\t') for line in self.log.read_text().splitlines() if not line.endswith('\tinit')]
        self.assertEqual(calls, [['openrouter/vendor/limit', 'phase-1'],
                                 ['openrouter/vendor/ok', 'phase-1']])
        self.assertIn('trying the next model', result.stderr)

        # The same failure without a provider-limit signal stops the run.
        self.log.write_text('')
        result = self.run_script('scan_target.sh', 'acme/api', '1', FAIL_KIND='other')
        self.assertEqual(result.returncode, 1)
        calls = [line.split('\t') for line in self.log.read_text().splitlines() if not line.endswith('\tinit')]
        self.assertEqual(calls, [['openrouter/vendor/limit', 'phase-1']])
        self.assertIn('not a provider limit', result.stderr)

    def test_a_provider_policy_limits_the_scan_and_falls_back_only_to_a_subscription(self):
        (self.root / 'config/model.txt').write_text('zai-coding-plan/glm-5.4\n')
        (self.root / 'config/model-policy.json').write_text(json.dumps({
            'allowed_providers': ['zai-coding-plan', 'opencode-go'],
            'fallback_models': ['opencode-go/deepseek-v4.1-flash'],
        }))
        model_log = self.home / 'models.log'
        env_log = self.home / 'env.log'
        (self.home / 'bin/make').write_text(
            '#!/bin/sh\n'
            'set -e\n'
            'printf "%s\\t%s\\n" "${CODECOME_MODEL:-}" "$*" >> "$MAKE_LOG"\n'
            'if [ -n "${OPENROUTER_API_KEY:-}" ]; then echo leaked >> "$ENV_LOG"; fi\n'
            'for target in "$@"; do\n'
            '  if [ "$target" = init ]; then\n'
            '    mkdir -p .venv/bin .tools/codeql/linux64/current\n'
            '    printf "#!/bin/sh\\n" > .venv/bin/python3; chmod +x .venv/bin/python3\n'
            '    printf "#!/bin/sh\\n" > .tools/codeql/linux64/current/codeql; chmod +x .tools/codeql/linux64/current/codeql\n'
            '  fi\n'
            'done\n'
            'case "$*" in *phase-1*)\n'
            '  if [ "${CODECOME_MODEL:-}" = "zai-coding-plan/glm-5.4" ]; then\n'
            '    mkdir -p tmp\n'
            '    printf \'%s\\n\' \'{"type":"session.error","properties":{"error":{"data":{"statusCode":429,"message":"Usage limit reached"}}}}\' > "tmp/last-phase-1-$(date +%s%N).jsonl"\n'
            '    exit 2\n'
            '  fi\n'
            'esac\n'
            'exit 0\n')
        (self.home / 'bin/make').chmod(0o755)
        result = self.run_script('scan_target.sh', 'acme/web', '1', MAKE_LOG=str(model_log),
                                 ENV_LOG=str(env_log), ZAI_API_KEY='zai-key',
                                 OPENCODE_API_KEY='go-key', OPENROUTER_API_KEY='router-key')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [line.split('\t') for line in model_log.read_text().splitlines()]
        self.assertEqual([call for call in calls if call[1] != 'init'],
                         [['zai-coding-plan/glm-5.4', 'phase-1'],
                          ['opencode-go/deepseek-v4.1-flash', 'phase-1']])
        self.assertFalse(env_log.exists() and env_log.read_text().strip())
        self.assertIn('trying the next model', result.stderr)

        # An OpenRouter-only saved chain fails before spending instead of using the paid default.
        (self.root / 'config/model.txt').write_text('openrouter/vendor/x\n')
        (self.root / 'config/model-policy.json').write_text(json.dumps({
            'allowed_providers': ['zai-coding-plan', 'opencode-go'], 'fallback_models': []}))
        model_log.write_text('')
        result = self.run_script('scan_target.sh', 'acme/web', '1', MAKE_LOG=str(model_log),
                                 ZAI_API_KEY='zai-key', OPENCODE_API_KEY='go-key',
                                 OPENROUTER_API_KEY='router-key')
        self.assertEqual(result.returncode, 78)
        self.assertIn('no allowed provider/model', result.stderr)
        self.assertFalse(any('openrouter' in line for line in model_log.read_text().splitlines()))

    def test_each_phase_runs_with_the_key_of_its_own_provider(self):
        (self.root / 'config/scan-overrides.json').write_text(json.dumps(
            {'global_phase_models': {'1': 'zai-coding-plan/glm-5.4', '2': 'openrouter/vendor/router'}}))
        # Show which keys reach a phase: the scanner hands OpenCode the Z.AI key under its own name.
        (self.home / 'bin/make').write_text(MAKE.replace('"$*"', '"$*${ZHIPU_API_KEY:+ zhipu}${OPENROUTER_API_KEY:+ openrouter}"'))

        def calls():
            return [line.split('\t') for line in self.log.read_text().splitlines()]

        # A missing key for the first phase stops the target before any phase is run.
        result = self.run_script('scan_target.sh', 'acme/web', '1 2', OPENROUTER_API_KEY='router-key', ZAI_API_KEY='')
        self.assertEqual(result.returncode, 78)
        self.assertIn('ZAI_API_KEY is not set for model zai-coding-plan/glm-5.4', result.stderr)
        self.assertEqual(calls(), [['', 'init openrouter']])
        # A later phase is checked when its turn comes, so the phases before it have already run.
        self.log.write_text('')
        result = self.run_script('scan_target.sh', 'acme/web', '1 2', OPENROUTER_API_KEY='', ZAI_API_KEY='zai-key')
        self.assertEqual(result.returncode, 78)
        self.assertIn('OPENROUTER_API_KEY is not set for model openrouter/vendor/router', result.stderr)
        self.assertEqual(calls(), [['zai-coding-plan/glm-5.4', 'phase-1 zhipu']])
        self.log.write_text('')
        result = self.run_script('scan_target.sh', 'acme/web', '1 2', OPENROUTER_API_KEY='router-key', ZAI_API_KEY='zai-key')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls(), [['zai-coding-plan/glm-5.4', 'phase-1 zhipu openrouter'],
                                   ['openrouter/vendor/router', 'phase-2 zhipu openrouter']])

    def test_unavailable_prerequisites_stop_before_any_phase(self):
        result = self.run_script('scan_target.sh', 'acme/web', '1', OPENROUTER_API_KEY='')
        self.assertEqual(result.returncode, 78)
        self.assertIn('OPENROUTER_API_KEY', result.stderr)
        result = self.run_script('scan_target.sh', 'acme/web', '1', FAKE_DOCKER_EXIT='1')
        self.assertEqual(result.returncode, 78)
        self.assertIn('docker_access.sh', result.stderr)
        self.assertEqual(self.targets(), ['init'])

    def test_one_writer_per_workspace_and_invalid_input_fails_closed(self):
        work = self.root / 'runs/acme-web'
        work.mkdir(parents=True)
        with (work / '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.run_script('scan_target.sh', 'acme/web', '1', '--prepare-only')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('already active', result.stderr)
        result = self.run_script('scan_target.sh', '../etc', '1', '--prepare-only')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('owner/name', result.stderr)
        (self.root / 'config/scan-overrides.json').write_text('broken')
        result = self.run_script('scan_target.sh', 'acme/web', '1', '--prepare-only')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / 'runs/acme-web/src').exists())

    def test_cycle_runs_the_pool_and_publishes_the_queue(self):
        (self.root / 'config/repos.txt').write_text('# pool\nacme/web\nacme/api\n')
        queue = self.root / 'state/cycle-queue.json'
        result = self.run_script('scan_cycle.sh', '1', T4P_CYCLE_QUEUE_FILE=str(queue))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.targets().count('phase-1'), 2)
        self.assertEqual(json.loads(queue.read_text()), [])
        self.assertTrue((self.root / 'runs/runner.log').is_file())
        (self.root / 'config/repos.txt').unlink()
        result = self.run_script('scan_cycle.sh', '1')
        self.assertEqual(result.returncode, 78)
        self.assertIn('missing', result.stderr)

    def test_scheduler_refreshes_the_model_lists_the_dashboard_shows(self):
        app = self.home / 'app'
        shutil.copytree(SCRIPTS, app / 'scripts')
        catalog_log = self.home / 'catalog.log'
        # Stand in for the refresher so that no provider is contacted.
        (app / 'scripts/model_catalog.py').write_text('''#!/usr/bin/env python3
import os, sys, time
with open(os.environ["CATALOG_LOG"], "a") as log:
    log.write(f"{time.time():.3f} {' '.join(sys.argv[1:])}\\n")
''')
        (self.root / 'config/repos.txt').write_text('acme/web\n')
        (self.root / 'config/schedule.json').write_text(json.dumps({'enabled': False}))
        process = subprocess.Popen(['bash', str(app / 'scripts/scan_loop.sh')], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, env=self.env(T4P_POLL_SECONDS='1', T4P_CATALOG_SECONDS='2', CATALOG_LOG=str(catalog_log)))
        self.addCleanup(process.kill)
        self.wait_for(lambda: catalog_log.exists() and len(catalog_log.read_text().splitlines()) >= 2)
        process.terminate()
        output = process.communicate(timeout=20)[0]
        self.assertEqual(process.returncode, 0, output)
        self.assertIn('scanner loop stopped', output)
        lines = catalog_log.read_text().splitlines()
        # Once at startup, then no sooner than the saved interval.
        self.assertEqual([line.split(' ', 1)[1] for line in lines[:2]], [f'--data-root {self.root}'] * 2)
        stamps = [float(line.split(' ', 1)[0]) for line in lines[:2]]
        self.assertGreaterEqual(stamps[1] - stamps[0], 1.5)

    def test_scheduler_pauses_runs_cycles_and_retries_what_could_not_start(self):
        app = self.home / 'app'
        shutil.copytree(SCRIPTS, app / 'scripts')
        cycle_log = self.home / 'cycle.log'
        # Stand in for a cycle so the scheduler's own behaviour stays visible.
        # Left without an executable bit: the loop invokes it through bash.
        (app / 'scripts/scan_cycle.sh').write_text('#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$CYCLE_LOG"\nexit "${CYCLE_EXIT:-0}"\n')
        (self.root / 'config/repos.txt').write_text('acme/web\n')
        schedule = self.root / 'config/schedule.json'
        loop = ['bash', str(app / 'scripts/scan_loop.sh')]
        # The model lists are refreshed separately (see the test above); keep this one offline.
        base = {'T4P_POLL_SECONDS': '1', 'T4P_RETRY_SECONDS': '5', 'T4P_CATALOG_SECONDS': '0', 'CYCLE_LOG': str(cycle_log)}

        def start(**extra):
            process = subprocess.Popen(loop, env=self.env(**base, **extra), stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True)
            self.addCleanup(process.kill)
            return process

        def stop(process):
            process.terminate()
            return process.communicate(timeout=20)[0]

        schedule.write_text(json.dumps({'enabled': False, 'submit_advisories': True}))
        process = start()
        self.wait_for(lambda: self.state()['status'] == 'disabled')
        self.assertNotEqual(self.run_script('scan_loop.sh').returncode, 0)   # one loop at a time
        output = stop(process)
        self.assertEqual(process.returncode, 0, output)
        self.assertIn('scanner paused', output)
        self.assertIn('scanner loop stopped', output)
        self.assertFalse(cycle_log.exists())

        schedule.write_text(json.dumps({'enabled': True, 'interval_minutes': 360, 'phases': '1 2', 'jobs': 1,
                                        'submit_advisories': True, 'advisory_dry_run': True, 'max_advisories_per_cycle': 3}))
        process = start()
        self.wait_for(lambda: (self.state()['status'], self.state()['last_exit']) == ('waiting', 0))
        state = self.state()
        self.assertEqual((state['enabled'], state['phases'], state['next_run'] - state['last_run']), (True, '1 2', 360 * 60))
        output = stop(process)
        self.assertEqual(cycle_log.read_text().splitlines(), ['1 2'])
        self.assertEqual(json.loads((self.root / 'state/cycle-queue.json').read_text()), [])
        self.assertIn('submission step (preview, at most 3)', output)
        self.assertIn('"previewed": []', output)

        schedule.write_text(json.dumps({'enabled': True, 'interval_minutes': 360, 'submit_advisories': False}))
        (self.root / 'state/loop.json').write_text(json.dumps({'last_run': 0}))   # due now
        process = start(CYCLE_EXIT='78')
        self.wait_for(lambda: (self.state()['status'], self.state()['last_exit']) == ('waiting', 78))
        output = stop(process)
        state = self.state()
        self.assertEqual(state['next_run'] - state['last_run'], 5)   # nothing was spent, so retry soon
        self.assertIn('could not start', output)
        self.assertNotIn('submission step', output)
        self.assertIn('phases: \'1 2 3 4\'', output)   # a missing selection falls back to the default

    def test_scheduler_runs_a_target_requested_from_the_dashboard_while_paused(self):
        app = self.home / 'app'
        shutil.copytree(SCRIPTS, app / 'scripts')
        run_log = self.home / 'target.log'
        # Left without an executable bit: the loop invokes it through bash.
        (app / 'scripts/scan_target.sh').write_text(
            '#!/bin/sh\nIFS="|"\nprintf \'%s\\n\' "$T4P_USE_TARGET_PHASES|$*" >> "$RUN_LOG"\n')
        (self.root / 'config/repos.txt').write_text('owner/project\n')
        (self.root / 'config/schedule.json').write_text(json.dumps({'enabled': False}))
        requests = self.root / 'state/run-now'
        requests.mkdir(parents=True)
        (requests / 'owner%2Fproject').write_text('owner/project\n')
        process = subprocess.Popen(['bash', str(app / 'scripts/scan_loop.sh')], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True,
                                   env=self.env(T4P_POLL_SECONDS='1', T4P_CATALOG_SECONDS='0', RUN_LOG=str(run_log)))
        self.addCleanup(process.kill)
        self.wait_for(lambda: run_log.exists() and run_log.read_text().splitlines())
        self.assertEqual(run_log.read_text().splitlines(), ['1|owner/project|1 2 3 4'])
        self.assertFalse((requests / 'owner%2Fproject').exists())
        self.wait_for(lambda: json.loads((self.root / 'state/cycle-queue.json').read_text()) == [])
        (requests / 'gone%2Fproject').write_text('gone/project\n')
        self.wait_for(lambda: not (requests / 'gone%2Fproject').exists())
        process.terminate()
        output = process.communicate(timeout=20)[0]
        self.assertEqual(process.returncode, 0, output)
        self.assertIn('scanner loop stopped', output)
        self.assertEqual(run_log.read_text().splitlines(), ['1|owner/project|1 2 3 4'])


    def test_scheduler_takes_parallel_targets_from_the_manual_queue(self):
        app = self.home / 'app'
        shutil.copytree(SCRIPTS, app / 'scripts')
        run_log = self.home / 'target.log'
        release = self.home / 'release'
        (app / 'scripts/scan_target.sh').write_text(
            '#!/bin/sh\n'
            'printf \'%s\\n\' "$1" >> "$RUN_LOG"\n'
            'while [ ! -f "$RELEASE" ]; do sleep 0.1; done\n')
        (self.root / 'config/repos.txt').write_text('owner/project\nother/project\n')
        (self.root / 'config/schedule.json').write_text(json.dumps({'enabled': False, 'jobs': 2}))
        requests = self.root / 'state/run-now'
        requests.mkdir(parents=True)
        (requests / 'owner%2Fproject').write_text('owner/project\n')
        (requests / 'other%2Fproject').write_text('other/project\n')
        process = subprocess.Popen(['bash', str(app / 'scripts/scan_loop.sh')], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True,
                                   env=self.env(T4P_POLL_SECONDS='1', T4P_CATALOG_SECONDS='0',
                                                RUN_LOG=str(run_log), RELEASE=str(release)))
        self.addCleanup(process.kill)
        self.wait_for(lambda: run_log.exists() and len(run_log.read_text().splitlines()) == 2)
        self.assertEqual(sorted(run_log.read_text().splitlines()), ['other/project', 'owner/project'])
        release.touch()
        self.wait_for(lambda: json.loads((self.root / 'state/cycle-queue.json').read_text()) == [])
        self.assertFalse((requests / 'owner%2Fproject').exists())
        self.assertFalse((requests / 'other%2Fproject').exists())
        process.terminate()
        output = process.communicate(timeout=20)[0]
        self.assertEqual(process.returncode, 0, output)

    def test_scheduler_resumes_an_interrupted_run_on_startup(self):
        app = self.home / 'app'
        shutil.copytree(SCRIPTS, app / 'scripts')
        run_log = self.home / 'target.log'
        # Left without an executable bit: the loop invokes it through bash.
        (app / 'scripts/scan_target.sh').write_text(
            '#!/bin/sh\nIFS="|"\nprintf \'%s\\n\' "$T4P_USE_TARGET_PHASES|$*" >> "$RUN_LOG"\n')
        (self.root / 'config/repos.txt').write_text('owner/project\n')
        (self.root / 'config/schedule.json').write_text(json.dumps({
            'enabled': True, 'interval_minutes': 360, 'phases': '1 2 3 4', 'run_on_start': False,
        }))
        work = self.root / 'runs/owner-project'
        work.mkdir(parents=True)
        (work / 'meta.json').write_text(json.dumps({
            'repo': 'owner/project', 'started_at': '2026-02-01T10:00:00+00:00',
        }))
        (work / 'events.jsonl').write_text(''.join(json.dumps(event) + '\n' for event in [
            {'ts': '2026-02-01T10:01:00Z', 'phase': '2', 'state': 'done', 'exit': 0},
            {'ts': '2026-02-01T10:02:00Z', 'phase': '3', 'state': 'running', 'exit': 0},
        ]))
        process = subprocess.Popen(['bash', str(app / 'scripts/scan_loop.sh')], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True,
                                   env=self.env(T4P_POLL_SECONDS='1', T4P_CATALOG_SECONDS='0', RUN_LOG=str(run_log)))
        self.addCleanup(process.kill)
        self.wait_for(lambda: run_log.exists() and run_log.read_text().splitlines())
        self.assertEqual(run_log.read_text().splitlines(), ['0|owner/project|3 4'])
        self.assertFalse((self.root / 'state/run-now/owner%2Fproject').exists())
        process.terminate()
        output = process.communicate(timeout=20)[0]
        self.assertEqual(process.returncode, 0, output)
        self.assertIn('resuming interrupted run of owner/project', output)
        self.assertIn('manual run of owner/project finished (exit 0)', output)


if __name__ == '__main__':
    unittest.main()
