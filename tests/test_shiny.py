import base64
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

import app as dex
from addon_data import AddonCatalog
import test_addons


class ShinyPreviewTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_addons.AddonTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.project = self.fixture.project
        self.root = self.project / 'source/cobblemon/common/src/main/resources'
        self.textures = {}
        for name, color in [('base', 'green'), ('base_shiny', 'yellow'),
                            ('ocean', 'blue'), ('ocean_shiny', 'red')]:
            image = io.BytesIO()
            Image.new('RGBA', (2, 2), color).save(image, format='PNG')
            self.textures[name] = image.getvalue()
            path = self.root / f'assets/cobblemon/textures/{name}.png'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(image.getvalue())
        test_addons.write_json(self.root, 'assets/cobblemon/bedrock/pokemon/models/test.geo.json', {
            'minecraft:geometry': [{'description': {'texture_width': 2, 'texture_height': 2},
                                    'bones': [{'name': 'body', 'cubes': [
                                        {'origin': [0, 0, 0], 'size': [1, 1, 1], 'uv': [0, 0]}]}]}]})
        test_addons.write_json(self.root, 'assets/cobblemon/bedrock/pokemon/resolvers/test.json', {
            'species': 'cobblemon:bulbasaur', 'variations': [
                {'aspects': [], 'model': 'cobblemon:test.geo', 'texture': 'cobblemon:textures/base.png'},
                {'aspects': ['shiny'], 'texture': 'cobblemon:textures/base_shiny.png'},
                {'aspects': ['ocean'], 'texture': 'cobblemon:textures/ocean.png'},
                {'aspects': ['ocean', 'shiny'], 'texture': 'cobblemon:textures/ocean_shiny.png'},
            ]})
        self.fixture.catalog.refresh()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        change = patch.object(dex, 'BASE_DIR', Path(temporary.name))
        change.start()
        self.addCleanup(change.stop)

    def test_entry_exposes_shiny_for_the_selected_form_and_models_use_matching_textures(self):
        response = self.fixture.client.get('/dex/bulbasaur?form=ocean')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('data-shiny-toggle', html)
        self.assertIn('aria-label="Shiny appearance" aria-pressed="false"', html)
        regular = re.search(r'data-regular-model-url="([^"]+)"', html).group(1)
        shiny = re.search(r'data-shiny-model-url="([^"]+)"', html).group(1)
        self.assertNotEqual(regular, shiny)
        for url, texture in [(regular, 'ocean'), (shiny, 'ocean_shiny')]:
            model = self.fixture.client.get(url)
            self.addCleanup(model.close)
            self.assertEqual(model.status_code, 200)
            gltf = json.loads(model.data)
            self.assertEqual(base64.b64decode(gltf['images'][0]['uri'].split(',')[1]), self.textures[texture])
        # Both model cache files must remain usable after switching back.
        again = self.fixture.client.get(regular)
        self.addCleanup(again.close)
        self.assertEqual(again.status_code, 200)

    def test_shiny_specs_survive_disk_cache_reload(self):
        first = self.fixture.catalog.dataset()
        reloaded = AddonCatalog(self.project)
        with patch('addon_data.generator.build_rows', side_effect=AssertionError('must use cache')):
            rows = reloaded.dataset().rows
        self.assertEqual([row.get('pack_shiny_model_spec') for row in rows],
                         json.loads(json.dumps([row.get('pack_shiny_model_spec') for row in first.rows])))
        self.assertEqual([row.get('pack_shiny_model_id') for row in rows],
                         [row.get('pack_shiny_model_id') for row in first.rows])
        self.assertTrue(any(row.get('pack_shiny_model_id') for row in rows))

    def test_model_cache_is_private_supports_revalidation_and_bypasses_generation_lock(self):
        html = self.fixture.client.get('/dex/bulbasaur?form=ocean').get_data(as_text=True)
        url = re.search(r'data-regular-model-url="([^"]+)"', html).group(1)
        response = self.fixture.client.get(url)
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'private, max-age=86400, immutable')
        etag = response.headers['ETag']
        dataset = self.fixture.catalog.dataset()
        with patch.object(dataset, 'rows') as rows, patch.object(dex, '_PACK_MEDIA_LOCK') as lock, patch.object(
                dex, 'render_model', side_effect=AssertionError('cached model must not regenerate')):
            rows.__iter__.side_effect = AssertionError('cached model must not scan species rows')
            lock.__enter__.side_effect = AssertionError('cached file must not wait for model generation')
            cached = self.fixture.client.get(url, headers={'If-None-Match': etag})
        self.addCleanup(cached.close)
        self.assertEqual(cached.status_code, 304)
        self.assertEqual(cached.headers['Cache-Control'], response.headers['Cache-Control'])

    def test_grid_models_are_deferred_but_entry_models_have_direct_sources(self):
        for url in ('/', '/browse'):
            html = self.fixture.client.get(url).get_data(as_text=True)
            models = re.findall(r'<model-viewer\b[\s\S]*?>', html)
            self.assertTrue(models, url)
            for model in models:
                self.assertIn('data-model-src=', model)
                self.assertNotRegex(model, r'\ssrc=')
                self.assertIn('loading="eager"', model)
        html = self.fixture.client.get('/dex/bulbasaur').get_data(as_text=True)
        model = re.search(r'<model-viewer\b[\s\S]*?>', html).group(0)
        self.assertRegex(model, r'\ssrc=')
        self.assertNotIn('data-model-src=', model)

    def test_shiny_urls_respect_enabled_addons(self):
        html = self.fixture.client.get('/dex/bulbasaur?form=ocean').get_data(as_text=True)
        old_url = re.search(r'data-shiny-model-url="([^"]+)"', html).group(1)
        self.fixture.client.put('/api/addons', json={'enabled': []})
        stale = self.fixture.client.get(old_url)
        self.assertEqual(stale.status_code, 404)
        self.assertIn('no-store', stale.headers['Cache-Control'])
        html = self.fixture.client.get('/dex/bulbasaur').get_data(as_text=True)
        base_url = re.search(r'data-shiny-model-url="([^"]+)"', html).group(1)
        model = self.fixture.client.get(base_url)
        self.addCleanup(model.close)
        self.assertEqual(base64.b64decode(json.loads(model.data)['images'][0]['uri'].split(',')[1]),
                         self.textures['base_shiny'])

    def test_missing_shiny_texture_disables_the_button(self):
        (self.root / 'assets/cobblemon/textures/ocean_shiny.png').unlink()
        self.fixture.catalog.refresh()
        html = self.fixture.client.get('/dex/bulbasaur?form=ocean').get_data(as_text=True)
        button = re.search(r'<button[^>]*data-shiny-toggle[\s\S]*?</button>', html).group(0)
        self.assertIn('disabled', button)
        self.assertIn('No shiny preview available for this form', button)
        self.assertIn('data-shiny-model-url=""', html)

    def test_no_shiny_variation_does_not_advertise_the_regular_model_as_shiny(self):
        path = self.root / 'assets/cobblemon/bedrock/pokemon/resolvers/test.json'
        resolver = json.loads(path.read_text())
        resolver['variations'] = [variation for variation in resolver['variations']
                                  if 'shiny' not in variation['aspects']]
        path.write_text(json.dumps(resolver))
        self.fixture.catalog.refresh()
        html = self.fixture.client.get('/dex/bulbasaur?form=ocean').get_data(as_text=True)
        button = re.search(r'<button[^>]*data-shiny-toggle[\s\S]*?</button>', html).group(0)
        self.assertIn('disabled', button)
        self.assertIn('data-shiny-model-url=""', html)


if __name__ == '__main__':
    unittest.main()
