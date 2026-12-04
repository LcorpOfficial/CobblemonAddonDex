import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

import app as dex
from site_config import SiteConfig, load_site_config


ROOT = Path(__file__).resolve().parents[1]


class SiteConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def write_config(self, text):
        (self.directory / 'site.toml').write_text(text, encoding='utf-8')
        return load_site_config(self.directory)

    def install_config(self, config):
        for name, value in [('SITE_CONFIG', config), ('CUSTOM_DIR', self.directory)]:
            change = patch.object(dex, name, value)
            change.start()
            self.addCleanup(change.stop)

    def test_absent_and_example_settings_keep_existing_branding(self):
        self.assertEqual(load_site_config(self.directory), SiteConfig())
        self.write_config((ROOT / 'site.example.toml').read_text(encoding='utf-8'))
        self.assertEqual(load_site_config(self.directory), SiteConfig())

    def test_partial_settings_keep_unspecified_defaults(self):
        config = self.write_config('[site]\nname = "My Server"\n')
        self.assertEqual(config.name, 'My Server')
        self.assertEqual(config.short_name, 'Addon Dex')
        self.assertEqual(config.colors, {})
        self.assertIsNone(config.logo_path)

    def test_invalid_settings_explain_which_file_to_fix(self):
        for text in ('[site', '[site]\nname = 5', '[site]\nname = " "',
                     '[site]\nshort_name = ""', 'site = "bad"',
                     '[other]\nname = "wrong section"', '[site]\ntitle = "typo"',
                     '[colors]\naccent = "red"', '[colors]\naccent = 5',
                     '[colors]\nfont = "#123456"',
                     '[colors]\naccent = "</style><script>alert(1)</script>"'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'site.toml'):
                self.write_config(text)

    def test_logo_must_exist_inside_custom_folder(self):
        for filename in ('../logo.png', '/tmp/logo.png', 'nested/logo.png',
                         'logo.svg', 'site.toml', 'missing.png', 'C:/logo.png'):
            with self.subTest(filename=filename), self.assertRaisesRegex(ValueError, 'site.logo'):
                self.write_config(f'[site]\nlogo = "{filename}"')

    def test_branding_renders_consistently_and_text_is_escaped(self):
        Image.new('RGBA', (2, 2), 'blue').save(self.directory / 'logo.png')
        config = self.write_config('''[site]
name = "Community <Dex>"
short_name = "Our Dex"
description = "Discover our Pokémon."
logo = "logo.png"
footer_text = "<script>alert(1)</script>"
[colors]
accent = "#123456"
accent_dark = "#234567"
bg = "#112233"
theme = "#345678"
''')
        self.install_config(config)
        client = dex.app.test_client()
        with patch.object(dex, 'selected_addons', return_value=[]), patch.object(
                dex, 'addon_catalog', return_value=SimpleNamespace(addons=[], warnings=[])):
            response = client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('<title>Home | Community &lt;Dex&gt;</title>', html)
        self.assertIn('<h1>Community &lt;Dex&gt;</h1>', html)
        self.assertIn('Discover our Pokémon.', html)
        self.assertIn('name="apple-mobile-web-app-title" content="Our Dex"', html)
        self.assertIn('name="theme-color" content="#345678"', html)
        self.assertIn('--accent: #123456;', html)
        self.assertIn('--accent-dark: #234567;', html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertNotIn('Roundicons Freebies', html)

        manifest_response = client.get('/static/manifest.webmanifest?v=test')
        self.assertEqual(manifest_response.status_code, 200)
        self.assertEqual(manifest_response.mimetype, 'application/manifest+json')
        manifest = json.loads(manifest_response.data)
        self.assertEqual(manifest['name'], config.name)
        self.assertEqual(manifest['short_name'], config.short_name)
        self.assertEqual(manifest['description'], config.description)
        self.assertEqual(manifest['theme_color'], '#345678')
        self.assertEqual(manifest['background_color'], '#112233')
        logo_response = client.get(manifest['icons'][0]['src'])
        self.addCleanup(logo_response.close)
        self.assertEqual(logo_response.data, (self.directory / 'logo.png').read_bytes())
        self.assertEqual(logo_response.mimetype, 'image/png')
        self.assertEqual(logo_response.headers['Cache-Control'], 'no-cache')
        self.assertEqual(manifest_response.headers['Cache-Control'], 'no-cache')
        self.assertEqual(client.get('/custom/site.toml').status_code, 404)
        self.assertEqual(client.get('/custom/logo.png').status_code, 404)

    def test_default_logo_and_credit_remain_available(self):
        self.install_config(SiteConfig())
        client = dex.app.test_client()
        logo = client.get('/site-logo.png')
        self.addCleanup(logo.close)
        self.assertEqual(logo.data, (ROOT / 'static/images/logo.png').read_bytes())
        with patch.object(dex, 'selected_addons', return_value=[]), patch.object(
                dex, 'addon_catalog', return_value=SimpleNamespace(addons=[], warnings=[])):
            html = client.get('/').get_data(as_text=True)
        self.assertIn('Roundicons Freebies', html)

    def test_cache_version_changes_when_older_custom_files_change(self):
        # Copied files can have older mtimes than app.py; every signature matters.
        Image.new('RGBA', (2, 2), 'blue').save(self.directory / 'logo.png')
        config = self.write_config('[site]\nlogo = "logo.png"\n')
        self.install_config(config)
        settings = self.directory / 'site.toml'
        logo = self.directory / 'logo.png'
        os.utime(settings, (10, 10))
        os.utime(logo, (10, 10))
        initial = dex._site_asset_version()
        os.utime(settings, (20, 20))
        renamed = dex._site_asset_version()
        self.assertNotEqual(initial, renamed)
        os.utime(logo, (20, 20))
        self.assertNotEqual(renamed, dex._site_asset_version())


if __name__ == '__main__':
    unittest.main()
