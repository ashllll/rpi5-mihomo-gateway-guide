#!/usr/bin/env python3
"""Optional black-box hot-refresh check for a real Mihomo binary.

Set MIHOMO_TEST_BINARY to an isolated test binary. The fixture contains only
local controller traffic and loopback proxy fixtures, so it cannot send external traffic.
"""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

import yaml
from _tempdirs import temp_root

LOCAL_OPENER = build_opener(ProxyHandler({}))


def free_port():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        return listener.getsockname()[1]


def request(address, path, method='GET'):
    req = Request('http://' + address + path, method=method)
    with LOCAL_OPENER.open(req, timeout=2) as response:
        payload = response.read()
        return json.loads(payload) if payload else None


def wait_controller(process, address):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError('Mihomo exited during startup')
        try:
            request(address, '/version')
            return
        except (OSError, HTTPError, URLError, TimeoutError):
            time.sleep(0.1)
    raise RuntimeError('local Mihomo controller did not become ready')


def replace_provider(path, name):
    node = ({'name': 'REJECT', 'type': 'reject'} if name == 'REJECT' else {
        'name': name, 'type': 'http', 'server': '127.0.0.1', 'port': 1,
    })
    path.write_text(yaml.safe_dump({'proxies': [node]}, allow_unicode=True))


def check_transition(address, provider, expected):
    request(address, '/providers/proxies/' + quote(provider, safe=''), 'PUT')
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        proxies = request(address, '/providers/proxies/' + quote(provider, safe=''))
        group = request(address, '/proxies/' + quote('Media Admission Fixture', safe=''))
        actual = [entry['name'] for entry in proxies['proxies']]
        if actual == expected and group.get('all') == expected:
            if expected == ['REJECT'] and proxies['proxies'][0].get('type') != 'Reject':
                raise AssertionError('core did not load the REJECT sentinel as a reject proxy')
            now = group.get('now')
            if now not in expected:
                raise AssertionError(f'group auto selection is outside refreshed membership: {now!r}')
            if group.get('fixed'):
                raise AssertionError('fallback group unexpectedly has a fixed selection')
            return group
        time.sleep(0.1)
    raise AssertionError(f'provider did not hot-refresh to expected membership {expected!r}')


def check_preference(binary_path):
    class LocalProxy(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            self.send_response(200)
            self.end_headers()
            self.close_connection = False

        def do_HEAD(self):
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    proxy = ThreadingHTTPServer(('127.0.0.1', 0), LocalProxy)
    proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
    proxy_thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix='pref-', dir=temp_root()) as raw:
            directory = Path(raw)
            names = ['Fixture Good', 'Fixture Unreachable']
            nodes = [{'name': name, 'type': 'http', 'server': '127.0.0.1', 'port': port}
                     for name, port in zip(names, (proxy.server_port, free_port()))]
            allowed = {node['name']: '127.0.0.1:' + str(node['port']) for node in nodes}

            class Budget(socketserver.StreamRequestHandler):
                def handle(self):
                    query = json.loads(self.rfile.readline(4097))
                    permit = (query.get('protocol') == 'mihomo-budget-v1'
                              and allowed.get(query.get('name')) == query.get('addr')
                              and not query.get('dialer'))
                    self.wfile.write(json.dumps({'protocol': 'mihomo-budget-v1',
                                                 'allowed': permit}).encode() + b'\n')

            budget_path = directory / 'budget.sock'
            with socketserver.ThreadingUnixStreamServer(str(budget_path), Budget) as budget:
                budget_thread = threading.Thread(target=budget.serve_forever, daemon=True)
                budget_thread.start()
                provider = 'media-preference-fixture'
                provider_path = directory / 'providers' / (provider + '.yaml')
                config_path = directory / 'config.yaml'
                address = '127.0.0.1:' + str(free_port())
                config_path.write_text(yaml.safe_dump({
                    'mode': 'rule', 'log-level': 'silent', 'ipv6': False,
                    'external-controller': address,
                    'proxy-providers': {provider: {
                        'type': 'file', 'path': './providers/' + provider + '.yaml',
                        'payload': nodes,
                        'health-check': {'enable': True, 'lazy': False, 'interval': 1,
                                         'timeout': 500, 'expected-status': 204,
                                         'url': 'http://127.0.0.1:' + str(proxy.server_port) + '/health'},
                    }},
                    'proxy-groups': [{'name': 'Media Admission Fixture', 'type': 'fallback',
                                      'use': [provider], 'empty-fallback': 'REJECT',
                                      'expected-status': 204}],
                    'rules': ['MATCH,REJECT'],
                }))
                assert not provider_path.exists(), 'fixture must start without cached provider'
                process = subprocess.Popen(
                    [str(binary_path), '-d', str(directory), '-f', str(config_path)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env={**os.environ, 'MIHOMO_MEASUREMENT_SOCKET': str(budget_path)})
                try:
                    wait_controller(process, address)
                    version = request(address, '/version')
                    assert version.get('measurement_budget') == 'mihomo-budget-v1'
                    assert version.get('measurement_socket') == str(budget_path)
                    initial = request(address, '/providers/proxies/' + provider)
                    assert [node['name'] for node in initial['proxies']] == names, initial
                    provider_path.parent.mkdir(mode=0o700, exist_ok=True)
                    replacement = provider_path.with_suffix('.tmp')
                    replacement.write_text(yaml.safe_dump({'proxies': list(reversed(nodes))}))
                    replacement.replace(provider_path)
                    group = check_transition(address, provider, list(reversed(names)))
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        group = request(address, '/proxies/Media%20Admission%20Fixture')
                        actual = request(address, '/providers/proxies/' + provider)
                        dead = next(n for n in actual['proxies'] if n['name'] == names[1])
                        if group.get('now') == names[0] and dead.get('alive') is False:
                            break
                        time.sleep(0.1)
                    else:
                        raise AssertionError('unreachable first member did not fall back: ' + repr(group))
                    assert not group.get('fixed'), group
                    assert process.poll() is None
                    print(f'PASS: isolated Mihomo PID {process.pid}: no-cache full payload, '
                          'file-only reorder PUT, unreachable first → live backup, fixed empty')
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                    budget.shutdown()
    finally:
        proxy.shutdown()
        proxy.server_close()


def main():
    binary = os.environ.get('MIHOMO_TEST_BINARY')
    if not binary:
        print(
            'MISSING DEPENDENCY: MIHOMO_TEST_BINARY is required for the real-core '
            'hot-refresh check; run scripts/preflight.sh --profile core in the CI '
            'core-build job (or set it to a built mihomo binary)',
            file=sys.stderr,
        )
        return 2
    binary_path = Path(binary).resolve()
    if not binary_path.is_file() or not os.access(binary_path, os.X_OK):
        raise ValueError('MIHOMO_TEST_BINARY must name an executable file')

    with tempfile.TemporaryDirectory(prefix='mihomo-media-core-') as raw:
        directory = Path(raw)
        provider_dir = directory / 'providers'
        provider_dir.mkdir(mode=0o700)
        provider_name = 'media-admission-fixture'
        provider_path = provider_dir / (provider_name + '.yaml')
        replace_provider(provider_path, 'Fixture Node A')
        port = free_port()
        config_path = directory / 'config.yaml'
        config_path.write_text(yaml.safe_dump({
            'mode': 'rule',
            'log-level': 'silent',
            'ipv6': False,
            'external-controller': f'127.0.0.1:{port}',
            'proxies': [],
            'proxy-providers': {
                provider_name: {
                    'type': 'file',
                    'path': './providers/' + provider_name + '.yaml',
                    'payload': [],
                    'health-check': {'enable': False},
                },
            },
            'proxy-groups': [{
                'name': 'Media Admission Fixture',
                'type': 'fallback',
                'use': [provider_name],
                'empty-fallback': 'REJECT',
            }],
            'rules': ['MATCH,REJECT'],
        }, allow_unicode=True))
        process = subprocess.Popen(
            [str(binary_path), '-d', str(directory), '-f', str(config_path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            address = f'127.0.0.1:{port}'
            wait_controller(process, address)
            pid = process.pid
            check_transition(address, provider_name, ['Fixture Node A'])
            replace_provider(provider_path, 'REJECT')
            check_transition(address, provider_name, ['REJECT'])
            replace_provider(provider_path, 'Fixture Node B')
            check_transition(address, provider_name, ['Fixture Node B'])
            if process.poll() is not None or process.pid != pid:
                raise AssertionError('Mihomo process restarted during provider refresh')
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
    print(f'PASS: isolated Mihomo PID {pid}: file provider node → REJECT → node without restart')
    check_preference(binary_path)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as error:
        print('FAIL: media core check: ' + type(error).__name__ + ': ' + str(error))
        raise SystemExit(1)
