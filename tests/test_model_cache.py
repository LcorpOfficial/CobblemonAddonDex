import json
import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import app as dex
import model_cache
import test_shiny


class PreparedModelTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_shiny.ShinyPreviewTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.dataset = self.fixture.fixture.catalog.dataset()
        self.output = dex.BASE_DIR / 'data/models'

    def test_build_deduplicates_forms_prepares_shinies_and_reuses_existing_files(self):
        references = list(model_cache.model_references(self.dataset.rows))
        self.assertEqual(len(references), 4)
        self.assertTrue(any(row.get('pack_shiny_model_id') for row in self.dataset.rows))
        updates = []
        self.assertEqual(model_cache.prebuild_models(self.dataset, self.output,
                         progress=lambda *args: updates.append(args)), (4, 4))
        self.assertEqual(updates[-1], (4, 4, 4))
        original = {file.name: file.read_bytes() for file in self.output.glob('*.gltf')}
        with patch.object(model_cache, 'write_model', side_effect=AssertionError('must reuse model')):
            self.assertEqual(model_cache.prebuild_models(self.dataset, self.output), (0, 4))
        self.assertEqual(original, {file.name: file.read_bytes() for file in self.output.glob('*.gltf')})

    def test_fresh_visitors_use_prepared_models_without_conversion(self):
        model_cache.prebuild_models(self.dataset, self.output)
        dex.preload_site_cache()

        def visit(_index):
            client = dex.app.test_client()
            for path in ('/', '/browse', '/dex/bulbasaur?form=ocean'):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                urls = set(re.findall(r'(?:data-model-src|data-regular-model-url|data-shiny-model-url)="([^"]+)"',
                                      response.get_data(as_text=True)))
                self.assertTrue(urls)
                for url in urls:
                    with client.get(url) as model:
                        self.assertEqual(model.status_code, 200)
                        self.assertEqual(json.loads(model.data)['asset']['version'], '2.0')

        with patch.object(dex, 'render_model', side_effect=AssertionError('visitor must not convert models')):
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(visit, range(4)))

    def test_failed_publication_cleans_up_temporary_file(self):
        model_id, reference = next(model_cache.model_references(self.dataset.rows))
        output = self.output / f'{self.dataset.key}-{model_id}.gltf'
        with patch('model_cache.Path.replace', side_effect=OSError('interrupted publication')):
            with self.assertRaisesRegex(OSError, 'interrupted publication'):
                model_cache.write_model(output, self.dataset.resources, reference,
                                        renderer=lambda *_args: b'complete model')
        self.assertFalse(output.exists())
        self.assertEqual(list(self.output.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
