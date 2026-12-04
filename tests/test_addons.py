import io
import json
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import app as dex
from addon_data import AddonCatalog, merge_payload


def write_json(root, path, payload):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload), encoding="utf-8")


class AddonTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name)
        root = self.project / 'source/cobblemon/common/src/main/resources'
        self.base = {
            'name': 'Bulbasaur', 'implemented': True, 'nationalPokedexNumber': 1,
            'primaryType': 'grass', 'secondaryType': 'poison', 'height': 7, 'weight': 69,
            'abilities': ['overgrow', 'h:chlorophyll'],
            'baseStats': {'hp': 45, 'attack': 49, 'defence': 49, 'special_attack': 65,
                          'special_defence': 65, 'speed': 45},
            'moves': ['1:tackle', 'tm:solarbeam'],
        }
        write_json(root, 'data/cobblemon/species/generation1/bulbasaur.json', self.base)
        write_json(root, 'data/cobblemon/species/generation1/charmander.json',
                   {**self.base, 'name': 'Charmander', 'primaryType': 'fire', 'secondaryType': None})
        write_json(root, 'data/cobblemon/spawn_pool_world/bulbasaur.json', {
            'spawns': [{'id': 'base-spawn', 'pokemon': 'bulbasaur', 'type': 'pokemon',
                        'context': 'grounded', 'bucket': 'common', 'weight': 10,
                        'condition': {'biomes': ['minecraft:plains']}}]})
        write_json(root, 'assets/cobblemon/lang/en_us.json', {
            'cobblemon.species.bulbasaur.name': 'Bulbasaur',
            'cobblemon.species.bulbasaur.desc': 'Base description'})
        self.first = self.project / 'addons/10-first'
        write_json(self.first, 'pack.mcmeta', {'pack': {'description': {'text': 'First ', 'extra': [{'text': 'Addon'}]}}})
        write_json(self.first, 'data/first/species_additions/bulbasaur.json', {
            'target': 'cobblemon:bulbasaur', 'primaryType': 'water',
            'baseStats': {'attack': 95},
            'forms': [{'name': 'Ocean', 'aspects': ['ocean'], 'primaryType': 'water', 'height': 12}]})
        icon = io.BytesIO()
        Image.new('RGBA', (2, 2), 'blue').save(icon, format='PNG')
        self.icon = icon.getvalue()
        (self.first / 'pack.png').write_bytes(self.icon)
        self.second = self.project / 'addons/20-second.zip'
        with zipfile.ZipFile(self.second, 'w') as packed:
            packed.writestr('pack.mcmeta', json.dumps({'pack': {'description': 'Second Addon'}}))
            packed.writestr('data/second/species_additions/bulbasaur.json', json.dumps({
                'target': 'cobblemon:bulbasaur', 'primaryType': 'fire',
                'forms': [{'name': 'Volcano', 'aspects': ['volcano'], 'primaryType': 'fire'}]}))
        self.catalog = AddonCatalog(self.project)
        self.ids = [a.id for a in self.catalog.addons]
        self.catalog_patch = patch.object(dex, '_CATALOG', self.catalog)
        self.catalog_patch.start()
        self.addCleanup(self.catalog_patch.stop)
        dex._DATASET_ENTRIES.clear()
        self.client = dex.app.test_client()

    def row(self, selected, form='Base'):
        return next(row for row in self.catalog.dataset(selected).rows
                    if row['species_id'] == 'bulbasaur' and row['form_name'] == form)

    def test_selection_cookie_follows_https_and_local_http(self):
        for scheme, secure in [('http', False), ('https', True)]:
            with self.subTest(scheme=scheme):
                response = self.client.put('/api/addons', json={'enabled': []},
                                           base_url=f'{scheme}://localhost')
                self.assertEqual(response.status_code, 200)
                cookie = response.headers['Set-Cookie']
                self.assertEqual('Secure' in cookie, secure)
                self.assertIn('HttpOnly', cookie)
                self.assertIn('SameSite=Lax', cookie)

    def test_metadata_and_icon_from_folder_and_zip(self):
        response = self.client.get('/api/addons')
        self.assertEqual([a['name'] for a in response.json['addons']], ['First Addon', 'Second Addon'])
        self.assertEqual(self.client.get(response.json['addons'][0]['icon_url']).data, self.icon)
        html = self.client.get('/').get_data(as_text=True)
        self.assertLess(html.index('>Browse</a>'), html.index('>Dictionary</a>'))
        self.assertLess(html.index('>Dictionary</a>'), html.index('<summary>Addons 2/2</summary>'))

    def test_partial_override_preserves_base_and_forms(self):
        row = self.row([self.ids[0]])
        self.assertEqual(row['type_1'], 'water')
        self.assertEqual(row['type_2'], 'poison')
        self.assertEqual(row['stat_attack'], '95')
        self.assertEqual(row['stat_hp'], '45')
        self.assertEqual(row['ability_1'], 'overgrow')
        self.assertIn('tackle', row['moves'].lower())
        self.assertEqual(row['height'], '7')
        self.assertTrue(json.loads(row['spawn_entries_json']))
        self.assertEqual(self.row([self.ids[0]], 'Ocean')['height'], '12')

    def test_priority_and_removing_one_addon_retains_other(self):
        self.assertEqual(self.row(self.ids)['type_1'], 'fire')
        self.assertEqual(self.row([self.ids[0]])['type_1'], 'water')
        self.assertEqual(self.row([])['type_1'], 'grass')
        self.assertEqual({r['form_name'] for r in self.catalog.dataset(self.ids).rows
                          if r['species_id'] == 'bulbasaur'}, {'Base', 'Ocean', 'Volcano'})

    def test_results_exclude_untouched_base_and_disabled_addon(self):
        self.assertEqual(len(self.client.get('/api/search?q=charmander').json), 0)
        self.assertTrue(self.client.get('/api/search?q=bulbasaur').json)
        self.assertEqual(self.client.put('/api/addons', json={'enabled': []}).status_code, 200)
        self.assertEqual(self.client.get('/api/search?q=bulbasaur').json, [])
        self.assertIn('No addon Pokémon', self.client.get('/').get_data(as_text=True))

    def test_featured_entries_only_use_enabled_addon_species(self):
        self.client.put('/api/addons',json={'enabled':[self.ids[0]]})
        with patch.object(dex,'render_template',wraps=dex.render_template) as render:
            self.assertEqual(self.client.get('/').status_code,200)
        self.assertEqual({entry['species_id'] for entry in render.call_args.kwargs['featured']},{'bulbasaur'})
        self.client.put('/api/addons',json={'enabled':[]})
        with patch.object(dex,'render_template',wraps=dex.render_template) as render:
            self.assertEqual(self.client.get('/').status_code,200)
        self.assertEqual(render.call_args.kwargs['featured'],[])

    def test_no_installed_addons_has_no_featured_entries(self):
        self.catalog.addons=[]
        with patch.object(dex,'render_template',wraps=dex.render_template) as render, patch.object(
                dex,'load_entries',side_effect=AssertionError('Empty home should not normalize base records')), patch.object(
                self.catalog,'dataset',side_effect=AssertionError('Empty home should not compile base records')):
            self.assertEqual(self.client.get('/').status_code,200)
        self.assertEqual(render.call_args.kwargs['featured'],[])

    def test_base_entry_stays_active_after_last_modifying_addon_is_disabled(self):
        self.client.put('/api/addons', json={'enabled': [self.ids[0]]})
        before = self.client.get('/dex/bulbasaur?form=ocean')
        self.assertEqual(before.status_code, 200)
        self.client.put('/api/addons', json={'enabled': []})
        after = self.client.get('/dex/bulbasaur?form=ocean')
        self.assertEqual(after.status_code, 200)
        self.assertIn('Showing base Cobblemon data', after.get_data(as_text=True))
        with self.client.application.test_request_context('/dex/bulbasaur', headers={
            'Cookie': f'{dex.ADDON_COOKIE}=[]'}):
            entry = next(e for e in dex.load_entries(include_base=True) if e['species_id'] == 'bulbasaur')
            self.assertEqual(entry['type_1'], 'Grass')
        self.client.put('/api/addons', json={'enabled': [self.ids[0]]})
        self.assertTrue(self.client.get('/api/search?q=bulbasaur').json)
        self.assertEqual(self.client.get('/dex/bulbasaur?form=ocean').status_code, 200)

    def test_selections_are_independent_between_clients_and_not_cached_publicly(self):
        another = dex.app.test_client()
        self.client.put('/api/addons', json={'enabled': []})
        self.assertEqual(self.client.get('/api/search?q=bulbasaur').json, [])
        self.assertTrue(another.get('/api/search?q=bulbasaur').json)
        self.assertIn('no-store', self.client.get('/browse').headers['Cache-Control'])

    def test_cache_reuses_combinations_and_persists_across_catalogs(self):
        first = self.catalog.dataset([self.ids[0]])
        self.assertIs(first, self.catalog.dataset([self.ids[0]]))
        reloaded = AddonCatalog(self.project)
        with patch('addon_data.generator.build_rows', side_effect=AssertionError('should use disk cache')):
            self.assertEqual(reloaded.dataset([self.ids[0]]).rows, first.rows)
        with ThreadPoolExecutor(max_workers=2) as pool:
            values = list(pool.map(lambda ids: self.row(ids)['type_1'], [[self.ids[0]], [self.ids[1]]]))
        self.assertEqual(values, ['water', 'fire'])

    def test_invalid_selection_is_rejected(self):
        for payload in ({}, {'enabled': 'all'}, {'enabled': ['missing']}, {'enabled': [None]}):
            self.assertEqual(self.client.put('/api/addons', json=payload).status_code, 400)

    def test_simultaneous_visitors_with_the_same_selection_share_normalized_data(self):
        with patch.object(dex, 'normalize_row', wraps=dex.normalize_row) as normalize:
            with ThreadPoolExecutor(max_workers=2) as pool:
                statuses = list(pool.map(lambda _: dex.app.test_client().get('/browse').status_code,
                                         range(2)))
        self.assertEqual(statuses, [200, 200])
        self.assertEqual(len(self.catalog.combinations), 1)
        self.assertEqual(len(dex._DATASET_ENTRIES), 1)
        self.assertEqual(normalize.call_count, len(self.catalog.dataset().rows))

    def test_selection_caches_are_bounded_and_evicted_data_reloads_from_disk(self):
        import addon_data
        with patch.object(addon_data, 'SELECTION_CACHE_LIMIT', 2), patch.object(dex, 'SELECTION_CACHE_LIMIT', 2):
            first = self.catalog.dataset([self.ids[0]])
            self.catalog.dataset([self.ids[1]])
            self.catalog.dataset([])
            self.assertEqual(len(self.catalog.combinations), 2)
            self.assertNotIn(first.key, self.catalog.combinations)
            with patch('addon_data.generator.build_rows', side_effect=AssertionError('must reuse disk cache')):
                self.assertEqual(self.catalog.dataset([self.ids[0]]).rows, first.rows)
            for selected in ([self.ids[0]], [self.ids[1]], []):
                self.catalog.dictionary(selected)
                with dex.app.test_request_context('/browse'):
                    with patch.object(dex, 'selected_addons', return_value=tuple(selected)):
                        dex.load_entries(include_base=True)
            self.assertEqual(len(self.catalog.dictionaries), 2)
            self.assertEqual(len(dex._DATASET_ENTRIES), 2)

    def test_combo_folder_can_contain_resourcepack_and_datapack_archives(self):
        folder = self.project / 'addons/30-combo'
        folder.mkdir()
        with zipfile.ZipFile(folder / 'data.zip', 'w') as z:
            z.writestr('pack.mcmeta', '{"pack":{"description":"Combo data"}}')
            z.writestr('data/combo/species_additions/test.json', '{"target":"cobblemon:charmander","height":22}')
        with zipfile.ZipFile(folder / 'resources.zip', 'w') as z:
            z.writestr('pack.mcmeta', '{"pack":{"description":"Combo resources"}}')
            z.writestr('assets/cobblemon/lang/en_us.json', '{"cobblemon.species.charmander.name":"Combo Charmander"}')
        self.catalog.refresh()
        combo = self.catalog.addons[-1]
        data = self.catalog.dataset([combo.id])
        row = next(r for r in data.rows if r['species_id'] == 'charmander')
        self.assertEqual(row['height'], '22')
        self.assertEqual(row['species_display_name'], 'Combo Charmander')
        self.assertEqual(data.visible_species, frozenset({'charmander'}))

    def test_spawn_only_addon_contributes_species(self):
        write_json(self.first, 'data/first/spawn_pool_world/charmander.json', {
            'spawns': [{'id': 'addon-spawn', 'pokemon': 'charmander', 'type': 'pokemon',
                        'context': 'grounded', 'bucket': 'rare', 'weight': 1}]})
        self.catalog.refresh()
        self.assertIn('charmander', self.catalog.dataset([self.ids[0]]).visible_species)

    def test_later_species_override_takes_priority_over_earlier_addition(self):
        third = self.project / 'addons/30-override'
        write_json(third, 'pack.mcmeta', {'pack': {'description': 'Override'}})
        write_json(third, 'data/cobblemon/species/generation1/bulbasaur.json', {'name': 'Bulbasaur', 'primaryType': 'ice'})
        self.catalog.refresh()
        row = next(r for r in self.catalog.dataset().rows if r['species_id'] == 'bulbasaur' and r['form_name'] == 'Base')
        self.assertEqual(row['type_1'], 'ice')
        self.assertEqual(row['stat_attack'], '95')

    def test_resourcepack_with_only_texture_override_contributes_base_species(self):
        root = self.project / 'source/cobblemon/common/src/main/resources'
        write_json(root, 'assets/cobblemon/bedrock/pokemon/resolvers/charmander.json', {
            'species': 'cobblemon:charmander', 'variations': [
                {'aspects': [], 'model': 'cobblemon:charmander.geo', 'texture': 'cobblemon:textures/charmander.png'}]})
        image = self.first / 'assets/cobblemon/textures/charmander.png'
        image.parent.mkdir(parents=True)
        image.write_bytes(self.icon)
        self.catalog.refresh()
        self.assertIn('charmander', self.catalog.dataset([self.ids[0]]).visible_species)

    def test_multiword_species_name_uses_complete_identity(self):
        root = self.project / 'source/cobblemon/common/src/main/resources'
        write_json(root, 'data/cobblemon/species/mr_mime.json', {**self.base, 'name': 'Mr. Mime'})
        write_json(self.first, 'data/first/species_additions/mime.json', {'target': 'cobblemon:mr_mime', 'primaryType': 'ice'})
        self.catalog.refresh()
        data = self.catalog.dataset([self.ids[0]])
        self.assertIn('mrmime', data.visible_species)
        mime = next(r for r in data.rows if r['species_id'] == 'mrmime')
        self.assertEqual(mime['type_1'], 'ice')
        self.assertEqual(mime['stat_hp'], '45')

    def test_translation_only_addon_keeps_entry_url_stable_when_disabled(self):
        write_json(self.first, 'assets/cobblemon/lang/en_us.json', {
            'cobblemon.species.charmander.name': 'Renamed Charmander'})
        self.catalog.refresh()
        self.client.put('/api/addons', json={'enabled': [self.ids[0]]})
        self.assertIn('Renamed Charmander', self.client.get('/dex/charmander').get_data(as_text=True))
        self.assertTrue(self.client.get('/api/search?q=renamed').json)
        self.client.put('/api/addons', json={'enabled': []})
        response = self.client.get('/dex/charmander')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Showing base Cobblemon data', response.get_data(as_text=True))

    def test_species_name_override_preserves_file_identity_and_base_fields(self):
        write_json(self.first, 'data/cobblemon/species/generation1/charmander.json', {
            'name': 'Different Name', 'primaryType': 'ice'})
        self.catalog.refresh()
        data = self.catalog.dataset([self.ids[0]])
        entry = next(row for row in data.rows if row['species_id'] == 'charmander')
        self.assertEqual(entry['stat_hp'], '45')
        self.assertEqual(entry['type_1'], 'ice')
        self.client.put('/api/addons', json={'enabled': [self.ids[0]]})
        self.assertEqual(self.client.get('/dex/charmander').status_code, 200)


class MergeTests(unittest.TestCase):
    def test_replacements_preserve_explicit_empty_null_and_false(self):
        merged = merge_payload({'moves': ['1:tackle'], 'secondaryType': 'poison', 'implemented': True},
                               {'moves': [], 'secondaryType': None, 'implemented': False})
        self.assertEqual(merged, {'moves': [], 'secondaryType': None, 'implemented': False})

    def test_addition_evolutions_append_and_moves_replace(self):
        merged = merge_payload({'evolutions': [{'id': 'old'}], 'moves': ['1:tackle']},
                               {'evolutions': [{'id': 'new'}], 'moves': ['1:growl']}, addition=True)
        self.assertEqual([e['id'] for e in merged['evolutions']], ['old', 'new'])
        self.assertEqual(merged['moves'], ['1:growl'])


if __name__ == '__main__':
    unittest.main()
