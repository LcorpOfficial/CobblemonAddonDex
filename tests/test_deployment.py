import importlib.util
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from flask import Flask, jsonify, request

import app as dex
from runtime_config import configure_proxy, selection_cache_limit

ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DeploymentTests(unittest.TestCase):
    def test_selection_cache_budget_is_configurable_and_validated(self):
        with patch.dict(os.environ, {'DEX_CACHE_SELECTIONS': '4'}):
            self.assertEqual(selection_cache_limit(), 4)
        for value in ('0', '-1', '9', 'many', '2.5'):
            with self.subTest(value=value), patch.dict(os.environ, {'DEX_CACHE_SELECTIONS': value}):
                with self.assertRaisesRegex(ValueError, 'DEX_CACHE_SELECTIONS'):
                    selection_cache_limit()

    def test_health_does_not_load_catalog_or_dataset(self):
        with patch.object(dex, 'addon_catalog', side_effect=AssertionError('catalog loaded')):
            response = dex.app.test_client().get('/healthz')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {'status': 'ok'})
        self.assertIn('no-store', response.headers['Cache-Control'])

    def proxy_response(self, enabled):
        app = Flask(__name__)
        with patch.dict(os.environ, {'DEX_TRUST_PROXY': enabled}):
            configure_proxy(app)

        @app.get('/')
        def index():
            return jsonify(secure=request.is_secure, remote=request.remote_addr,
                           host=request.host)

        return app.test_client().get('/', headers={
            'X-Forwarded-Proto': 'http, https',
            'X-Forwarded-For': '192.0.2.1, 198.51.100.2',
            'X-Forwarded-Host': 'untrusted.example.com',
        }).json

    def test_proxy_is_opt_in_for_windows_http(self):
        response = self.proxy_response('0')
        self.assertFalse(response['secure'])
        self.assertEqual(response['remote'], '127.0.0.1')
        self.assertEqual(response['host'], 'localhost')

    def test_proxy_trusts_only_one_hop_and_keeps_host(self):
        response = self.proxy_response('1')
        self.assertTrue(response['secure'])
        self.assertEqual(response['remote'], '198.51.100.2')
        self.assertEqual(response['host'], 'localhost')

    def test_hostname_rendering_rejects_config_injection(self):
        render = load_module('render_caddy', 'deploy/digitalocean/render_caddy.py').render
        self.assertIn('dex.example.com {\n', render('DEX.EXAMPLE.COM'))
        self.assertIn('reverse_proxy 127.0.0.1:5001', render('dex.example.com'))
        for domain in ('', 'localhost', 'https://dex.example.com', 'dex.example.com:443',
                       '*.example.com', 'bad..example.com', '-bad.example.com',
                       'example.com\n}\n:80 {', '127.0.0.1', 'x' * 64 + '.com'):
            with self.subTest(domain=domain), self.assertRaises(ValueError):
                render(domain)

    def test_ip_setup_uses_explicit_http_and_keeps_app_on_loopback(self):
        render = load_module('render_caddy', 'deploy/digitalocean/render_caddy.py').render
        self.assertEqual(render(ip='203.0.113.10'),
                         'http://203.0.113.10 {\n'
                         '    encode zstd gzip\n'
                         '    reverse_proxy 127.0.0.1:5001\n'
                         '}\n')

    def test_ip_rendering_rejects_urls_ports_and_config_injection(self):
        render = load_module('render_caddy', 'deploy/digitalocean/render_caddy.py').render
        for address in ('', 'dex.example.com', 'http://203.0.113.10', '203.0.113.10:80',
                        '999.0.0.1', '203.0.113.010', '::1',
                        '203.0.113.10\n}\n:80 {'):
            with self.subTest(address=address), self.assertRaises(ValueError):
                render(ip=address)

    def test_setup_requires_exactly_one_address_mode(self):
        render = load_module('render_caddy', 'deploy/digitalocean/render_caddy.py').render
        with self.assertRaises(ValueError):
            render()
        with self.assertRaises(ValueError):
            render('dex.example.com', ip='203.0.113.10')

    def test_release_excludes_runtime_and_normalizes_shell_newlines(self):
        package = load_module('release_package', 'deploy/package.py').package
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            (project / 'app.py').write_text('# app\n')
            for name in ('addons/secret.zip', 'data/cache.json', 'source/code.py',
                         '.venv/bin/python', '.env', 'deploy/__pycache__/test.pyc',
                         'custom/site.toml', 'custom/logo.png'):
                path = project / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'exclude')
            (project / 'site.example.toml').write_text('[site]\nname = "Example"\n')
            script = project / 'deploy/digitalocean/setup.sh'
            script.parent.mkdir(parents=True)
            script.write_bytes(b'#!/bin/bash\r\necho ready\r\n')
            output = package(project, project / 'dist/release.zip')
            with ZipFile(output) as archive:
                self.assertEqual(set(archive.namelist()), {
                    'app.py', 'site.example.toml', 'deploy/digitalocean/setup.sh'})
                self.assertNotIn(b'\r', archive.read('deploy/digitalocean/setup.sh'))

    def test_production_worker_warms_shared_dataset(self):
        config = runpy.run_path(str(ROOT / 'deploy/digitalocean/gunicorn.conf.py'))
        self.assertEqual(config['bind'], '127.0.0.1:5001')
        self.assertEqual(config['workers'], 1)
        self.assertEqual(config['worker_class'], 'gthread')
        with patch.object(dex, 'preload_site_cache') as warm:
            config['post_worker_init'](None)
        warm.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
