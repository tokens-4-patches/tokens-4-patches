import copy
import json
import os
import shlex
import socketserver
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / 'bootstrap/dashboard_tailnet.py'
HOST = 'node.example.ts.net'
KEY = HOST + ':8444'
TARGET = 'http://127.0.0.1:8767'
WEB = {'Handlers': {'/': {'Proxy': TARGET}}}
READY = {'TCP': {'8444': {'HTTPS': True}}, 'Web': {KEY: WEB}}
LEGACY = {
    'TCP': {'443': {'HTTPS': True}, '8443': {'HTTPS': True}},
    'Web': {HOST + ':443': {'Handlers': {'/old': {'Text': 'private sentinel'}}}},
    'AllowFunnel': {HOST + ':443': True, HOST + ':8443': False},
}


class MockDaemon(BaseHTTPRequestHandler):
    def reply(self, status, data, etag=None):
        self.send_response(status)
        if etag:
            self.send_header('ETag', etag)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_GET(self):
        if self.path == '/localapi/v0/status?peers=false':
            self.server.status_reads += 1
            status = self.server.status.copy()
            if self.server.logged_in.exists() or self.server.status_reads == self.server.external_login_at:
                status['BackendState'] = 'Running'
            self.reply(200, status)
        elif self.path == '/localapi/v0/serve-config':
            self.reply(200, self.server.config, self.server.etag)
        else:
            self.reply(404, None)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.posts.append(body)
        if self.path != '/localapi/v0/serve-config':
            self.reply(404, None)
        elif self.headers.get('If-Match') != self.server.etag:
            self.reply(412, None)
        elif self.server.write_status != 200 and not self.headers.get('User-Agent', '').startswith('curl/'):
            if self.server.race_on_denial:
                self.server.etag = 'b' * 64
            self.reply(self.server.write_status, 'private sentinel')
        else:
            if not self.server.ignore_write:
                self.server.config = body
            self.reply(200, None)

    def log_message(self, *args):
        pass


class DashboardTailnetTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        sock = str(root / 'socket')
        self.server = socketserver.UnixStreamServer(sock, MockDaemon)
        self.addCleanup(self.server.server_close)
        self.server.config = copy.deepcopy(LEGACY)
        self.server.status = {'BackendState': 'Running', 'Self': {'DNSName': HOST + '.', 'Online': True},
                              'CertDomains': [HOST]}
        self.server.logged_in = root / 'logged-in'
        self.server.status_reads = 0
        self.server.external_login_at = None
        self.server.etag = 'a' * 64
        self.server.posts = []
        self.server.write_status = 200
        self.server.race_on_denial = False
        self.server.ignore_write = False
        thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        ss = root / 'ss'
        ss.write_text('#!/bin/sh\ntest "$*" = "-Hlt sport = :8444" || exit 2\nprintf %s "$LISTENERS"\n')
        ss.chmod(0o755)
        cli = root / 'tailscale'
        self.calls = root / 'calls'
        cli.write_text('''#!/bin/sh
echo "login" >> "$CALLS"
test "$#" = 2 && test "$1" = "--socket=$TS_SOCKET" && test "$2" = login || exit 2
test -t 0 && test -t 1 && test -t 2 || exit 2
test "$DENIED" = 0 || exit 1
echo 'mock browser link'
touch "$LOGGED_IN"
''')
        cli.chmod(0o755)
        sudo = root / 'sudo'
        sudo.write_text('''#!/bin/sh
echo sudo >> "$CALLS"
test "$1" = -- || exit 2
shift
case "$1" in tailscale|curl) ;; *) exit 2 ;; esac
DENIED=0 exec "$@"
''')
        sudo.chmod(0o755)
        self.env = {**os.environ, 'TS_SOCKET': sock, 'PATH': f'{root}:{os.environ["PATH"]}', 'LISTENERS': '',
                    'DENIED': '0', 'CALLS': str(self.calls), 'LOGGED_IN': str(self.server.logged_in)}

    def invoke(self, *args, code=0):
        result = subprocess.run([str(SCRIPT), *args], env=self.env, capture_output=True, text=True, timeout=5,
                                start_new_session=True)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertNotIn('private sentinel', result.stderr + result.stdout)
        return result

    def deploy_in_terminal(self, answers, code=0):
        command = shlex.join([str(SCRIPT), '--tailnet-required'])
        result = subprocess.run(['script', '-qec', command, '/dev/null'], env=self.env,
                                input=answers, capture_output=True, text=True, timeout=5,
                                start_new_session=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout

    def test_interactive_login_then_rerun_while_running(self):
        self.server.status['BackendState'] = 'NeedsLogin'
        output = self.deploy_in_terminal('yes\n')
        self.assertIn('mock browser link', output)
        self.assertIn(f'https://{KEY}/', output)
        self.assertNotIn('Start login', self.deploy_in_terminal(''))
        self.assertEqual(self.calls.read_text().splitlines(), ['login'])
        self.assertEqual(len(self.server.posts), 1)

    def test_decline_and_concurrent_login(self):
        self.server.status['BackendState'] = 'NeedsLogin'
        self.deploy_in_terminal('\n', code=1)
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.server.posts)
        self.server.external_login_at = self.server.status_reads + 2
        self.assertIn(f'https://{KEY}/', self.deploy_in_terminal('y\n'))
        self.assertFalse(self.calls.exists())

    @unittest.skipIf(os.geteuid() == 0, 'root has no sudo fallback')
    def test_sudo_login_requires_separate_consent(self):
        self.server.status['BackendState'] = 'NeedsLogin'
        self.env['DENIED'] = '1'
        self.assertIn('with sudo?', self.deploy_in_terminal('y\nn\n', code=1))
        self.assertEqual(self.calls.read_text().splitlines(), ['login'])
        self.assertIn(f'https://{KEY}/', self.deploy_in_terminal('y\ny\n'))
        self.assertEqual(self.calls.read_text().splitlines(), ['login', 'login', 'sudo', 'login'])

    def test_add_and_reuse_preserving_all_existing_routes(self):
        expected = copy.deepcopy(LEGACY)
        expected['TCP'].update(READY['TCP'])
        expected['Web'].update(READY['Web'])
        for args, action in [((), 'Configured Tailscale route'),
                             (('--tailnet-required',), 'Keeping existing Tailscale route')]:
            self.assertEqual(self.invoke(*args).stdout.strip(), f'{action}: https://{KEY}/')
            self.assertEqual(self.server.posts, [expected])
            self.assertEqual(self.server.config, expected)

    def test_first_mapping(self):
        self.server.config = None
        self.invoke('--tailnet-required')
        self.assertEqual(self.server.posts, [READY])

    def test_existing_canonical_status_route_prevents_duplicate_listener(self):
        self.server.config['Web'][HOST + ':443'] = WEB
        for funnel in (True, False):
            self.server.config['AllowFunnel'][HOST + ':443'] = funnel
            self.assertIn(f'https://{HOST}/', self.invoke('--tailnet-required').stdout)
        self.assertEqual(self.server.posts, [])

    def test_port_collisions_are_never_written(self):
        for config in [
            {'TCP': {'8444': {'TCPForward': '127.0.0.1:9000'}}},
            {'Web': {KEY: WEB}},
            {'AllowFunnel': {KEY: True}},
            {**READY, 'AllowFunnel': {'alias:8444': True}},
            {**READY, 'Web': {KEY: {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:9000'}}}}},
            {**READY, 'Web': {KEY: {'Handlers': {**WEB['Handlers'], '/old': {'Text': 'old'}}}}},
            {**READY, 'Web': {**READY['Web'], 'alias:8444': WEB}},
            {'Foreground': {'session': READY}},
        ]:
            with self.subTest(config=config):
                self.server.config = config
                self.assertIn('collision', self.invoke().stderr)
                self.invoke('--tailnet-required', code=1)
                self.assertEqual(self.server.posts, [])

    def test_unavailable_or_unsigned_in(self):
        self.server.status['BackendState'] = 'NeedsLogin'
        self.assertIn('authenticate', self.invoke().stderr)
        self.invoke('--tailnet-required', code=1)
        self.env['TS_SOCKET'] += '.missing'
        self.assertIn('tailscaled', self.invoke().stderr)
        self.invoke('--tailnet-required', code=1)
        self.assertFalse(self.server.posts)
        self.assertFalse(self.calls.exists())

    def test_prerequisites(self):
        self.server.status['CertDomains'] = []
        self.assertIn('certificates', self.invoke('--tailnet-required', code=1).stderr)
        self.server.status['CertDomains'] = [HOST]
        self.env['LISTENERS'] = 'LISTEN'
        self.assertIn('TCP listener', self.invoke('--tailnet-required', code=1).stderr)
        self.server.etag = None
        self.assertIn('conditional', self.invoke('--tailnet-required', code=1).stderr)
        self.assertFalse(self.server.posts)

    def test_denied_or_racing_writes(self):
        for status, advice in [(403, 'authorized'), (412, 'changed')]:
            self.server.write_status = status
            self.assertIn(advice, self.invoke().stderr)
            self.invoke('--tailnet-required', code=1)
            self.assertEqual(self.server.config, LEGACY)
        self.assertFalse(self.calls.exists())

    @unittest.skipIf(os.geteuid() == 0, 'root has no sudo fallback')
    def test_admin_only_serve_after_login_requires_separate_consent(self):
        self.server.status['BackendState'] = 'NeedsLogin'
        self.server.write_status = 403
        output = self.deploy_in_terminal('y\nn\n', code=1)
        self.assertIn(f'Use sudo once to add tailnet-only HTTPS {KEY}', output)
        self.assertEqual(self.calls.read_text().splitlines(), ['login'])
        self.assertEqual(self.server.config, LEGACY)
        self.assertIn(f'https://{KEY}/', self.deploy_in_terminal('y\n'))
        self.assertEqual(self.calls.read_text().splitlines(), ['login', 'sudo'])
        expected = copy.deepcopy(LEGACY)
        expected['TCP'].update(READY['TCP'])
        expected['Web'].update(READY['Web'])
        self.assertEqual(self.server.config, expected)
        self.assertEqual(self.server.posts, [expected] * 3)

    @unittest.skipIf(os.geteuid() == 0, 'root has no sudo fallback')
    def test_admin_only_serve_race_does_not_overwrite(self):
        self.server.write_status = 401
        self.server.race_on_denial = True
        self.assertIn('routes changed', self.deploy_in_terminal('yes\n', code=1))
        self.assertEqual(self.server.config, LEGACY)
        self.assertEqual(self.calls.read_text().splitlines(), ['sudo'])

    def test_postcondition_and_invalid_option(self):
        self.invoke('--bad', code=2)
        self.assertEqual(self.server.posts, [])
        self.server.ignore_write = True
        self.assertIn('verify', self.invoke('--tailnet-required', code=1).stderr)


if __name__ == '__main__':
    unittest.main()
