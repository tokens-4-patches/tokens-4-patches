#!/usr/bin/env python3
"""Configure tailnet-only access after the public dashboard passes its loopback check."""
# Use the same local Serve API as `tailscale serve`, directly: the If-Match
# must cover OUR collision check, not a later read by a separate CLI process.
import argparse
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from contextlib import contextmanager

PORT = '8444'
UPSTREAM = 'http://127.0.0.1:8767'
CONFIG = '/localapi/v0/serve-config'
SOCKET = os.environ.get('TS_SOCKET', '/var/run/tailscale/tailscaled.sock')


class Unavailable(Exception):
    pass


class ServeDenied(Unavailable):
    pass


class LocalAPI(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(SOCKET)


def request(path, config=None, etag=None):
    conn = LocalAPI('local-tailscaled.sock', timeout=8)
    try:
        if config is None:
            conn.request('GET', path)
        else:
            conn.request('POST', path, json.dumps(config).encode(),
                         {'Content-Type': 'application/json', 'If-Match': etag})
        response = conn.getresponse()
        if response.status == 412:
            raise Unavailable('Serve routes changed during setup; rerun to recheck them.')
        if response.status in (401, 403):
            raise ServeDenied('Serve access denied; rerun in a terminal or as a user authorized to configure Serve.')
        if response.status != 200:
            raise Unavailable(f'tailscaled returned HTTP {response.status}; check Tailscale Serve support and permissions.')
        return (json.load(response) if config is None else None), response.getheader('ETag')
    finally:
        conn.close()


def port_entries(mapping):
    return {key: value for key, value in mapping.items() if key.rsplit(':', 1)[-1] == PORT}


def route_state(config, hostport):
    tcp = config.get('TCP', {})
    web = port_entries(config.get('Web', {}))
    funnel = port_entries(config.get('AllowFunnel', {}))
    # Foreground sessions may also own node listeners. Be conservative with
    # service listeners even though they normally use a separate virtual IP.
    for section in ('Foreground', 'Services'):
        for nested in config.get(section, {}).values():
            if route_state(nested, hostport) != 'free':
                return 'occupied'
    if any(value is not False for value in funnel.values()):
        return 'occupied'
    if PORT not in tcp and not web and not funnel:
        return 'free'
    handlers = {'/': {'Proxy': UPSTREAM}}
    if tcp.get(PORT) == {'HTTPS': True} and web == {hostport: {'Handlers': handlers}}:
        return 'ready'
    return 'occupied'


def node_status():
    return request('/localapi/v0/status?peers=false')[0]


@contextmanager
def foreground_terminal(advice):
    try:
        # Keep prompts and the one-time browser link out of installer logs.
        terminal = open('/dev/tty', 'r+b', buffering=0)
    except OSError:
        raise Unavailable(advice)
    with terminal:
        if os.tcgetpgrp(terminal.fileno()) != os.getpgrp():
            raise Unavailable(advice)
        yield terminal


def confirm(terminal, prompt):
    terminal.write((prompt + ' [y/N] ').encode())
    return terminal.readline().strip().lower() in (b'y', b'yes')


def interactive_login():
    advice = 'authenticate with tailscale login, or rerun setup in an interactive terminal.'
    if not shutil.which('tailscale'):
        raise Unavailable(f'install the Tailscale CLI and {advice}')
    with foreground_terminal(advice) as terminal:
        login = ['tailscale', f'--socket={SOCKET}', 'login']
        prompt = 'Tailscale is signed out. Start login and authorize this machine in a browser?'
        for elevated in (False, True):
            consent = confirm(terminal, prompt)
            # Another process might have completed login while we were waiting.
            status = node_status()
            if status.get('BackendState') != 'NeedsLogin':
                return status
            if not consent:
                raise Unavailable(advice)
            command = ['sudo', '--', *login] if elevated else login
            result = subprocess.run(command, stdin=terminal, stdout=terminal, stderr=terminal)
            status = node_status()
            if (status.get('BackendState') != 'NeedsLogin' or result.returncode != 1
                    or elevated or os.geteuid() == 0 or not shutil.which('sudo')):
                return status
            prompt = 'If login failed for lack of permission, retry tailscale login with sudo?'


def write_serve_config(config, etag, hostport):
    try:
        request(CONFIG, config, etag)
        return
    except ServeDenied as exc:
        if os.geteuid() == 0 or not shutil.which('sudo') or not shutil.which('curl'):
            raise
        advice = str(exc)

    with foreground_terminal(advice) as terminal:
        if not confirm(terminal, f'Use sudo once to add tailnet-only HTTPS {hostport} → {UPSTREAM}?'):
            raise Unavailable(advice)
        # Retry the exact denied POST with its original precondition. sudo gets
        # one local Serve request; it reads the password from the terminal and
        # curl reads the config from stdin. No privileged shell or operator grant.
        result = subprocess.run([
            'sudo', '--', 'curl', '--disable', '--silent', '--max-time', '8',
            '--noproxy', '*', '--unix-socket', SOCKET, '--output', '/dev/null',
            '--write-out', '%{http_code}', '--header', 'Content-Type: application/json',
            '--header', f'If-Match: {etag}', '--data-binary', '@-',
            'http://local-tailscaled.sock' + CONFIG,
        ], input=json.dumps(config).encode(), stdout=subprocess.PIPE, stderr=terminal)
        if result.stdout == b'412':
            raise Unavailable('Serve routes changed during setup; rerun to recheck them.')
        if result.returncode or result.stdout != b'200':
            raise Unavailable('privileged Serve update failed; check sudo and tailscaled permissions.')


def setup():
    status = node_status()
    if status.get('BackendState') == 'NeedsLogin':
        status = interactive_login()
    node = status.get('Self') or {}
    if status.get('BackendState') != 'Running' or node.get('Expired') or not node.get('Online'):
        raise Unavailable('connect and authenticate this machine to the tailnet, then rerun setup.')
    name = node.get('DNSName', '').rstrip('.')
    if not re.fullmatch(r'[A-Za-z0-9.-]+', name) or name not in (status.get('CertDomains') or []):
        raise Unavailable('enable MagicDNS and HTTPS certificates for this tailnet, then rerun setup.')
    hostport = f'{name}:{PORT}'
    config, etag = request(CONFIG)
    if config is None:  # tailscaled returns JSON null before the first Serve mapping
        config = {}
    # Respect a canonical HTTPS route the operator already pointed at public status.
    # Do not create a second listener or change the operator's exposure choice.
    canonical = f'{name}:443'
    if (config.get('TCP', {}).get('443') == {'HTTPS': True}
            and config.get('Web', {}).get(canonical, {}).get('Handlers', {}).get('/') == {'Proxy': UPSTREAM}):
        access = 'public Funnel' if config.get('AllowFunnel', {}).get(canonical) else 'tailnet only'
        print(f'Keeping existing Tailscale route ({access}): https://{name}/')
        return
    state = route_state(config, hostport)
    if state == 'occupied':
        raise Unavailable(f'port {PORT} is reserved by another Serve or Funnel configuration; review the collision.')
    if state == 'free':
        if not etag or not re.fullmatch('[0-9a-fA-F]{64}', etag):
            raise Unavailable('a version of tailscaled with conditional Serve updates is needed.')
        try:
            listeners = subprocess.check_output(['ss', '-Hlt', f'sport = :{PORT}'],
                                                stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.SubprocessError):
            raise Unavailable('install iproute2 (ss) to check the dedicated TCP port.')
        if listeners.strip():
            raise Unavailable(f'a local TCP listener already uses port {PORT}; review the collision.')
        config.setdefault('TCP', {})[PORT] = {'HTTPS': True}
        config.setdefault('Web', {})[hostport] = {'Handlers': {'/': {'Proxy': UPSTREAM}}}
        write_serve_config(config, etag, hostport)
        current, _ = request(CONFIG)
        if current is None or route_state(current, hostport) != 'ready':
            raise Unavailable('could not verify the new mapping; inspect tailscale serve status before retrying.')
    action = 'Keeping existing Tailscale route' if state == 'ready' else 'Configured Tailscale route'
    print(f'{action}: https://{hostport}/')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tailnet-required', action='store_true')
    args = parser.parse_args()
    try:
        setup()
        return 0
    except Unavailable as exc:
        reason = str(exc)
    except (OSError, http.client.HTTPException):
        reason = 'install/start tailscaled and check local socket access, then rerun setup.'
    except (ValueError, TypeError, AttributeError):
        reason = 'unexpected tailscaled status; check the installed Tailscale version.'
    print(f'Tailnet dashboard unavailable: {reason}', file=sys.stderr)
    return int(args.tailnet_required)


if __name__ == '__main__':
    sys.exit(main())
