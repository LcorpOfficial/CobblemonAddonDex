from copy import deepcopy
import io
import json
from html import unescape
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

import app as dex
from addon_data import AddonCatalog
from dictionary_data import move_powers


def write_json(root, path, value):
    output = root/path
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(value), encoding='utf-8')


class DictionaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.base = self.project/'source/cobblemon/common/src/main/resources'
        self.first = self.project/'addons/10-first'
        self.second = self.project/'addons/20-second'
        for root, name in [(self.first, 'First addon'), (self.second, 'Second addon')]:
            write_json(root, 'pack.mcmeta', {'pack': {'description': name}})
        write_json(self.base, 'assets/cobblemon/lang/en_us.json', {
            'cobblemon.move.tackle': 'Tackle', 'cobblemon.ability.overgrow': 'Overgrow',
            'item.cobblemon.leftovers': 'Leftovers', 'item.cobblemon.poke_ball': 'Poké Ball'})
        write_json(self.base, 'data/cobblemon/tms/tackle.json', {'moveName': 'tackle'})
        output = io.BytesIO()
        Image.new('RGBA', (16, 16), 'blue').save(output, format='PNG')
        self.icon = output.getvalue()
        image = self.base/'assets/cobblemon/textures/item/leftovers.png'
        image.parent.mkdir(parents=True)
        image.write_bytes(self.icon)
        self.raw = {
            'moves': {'tackle': {'name': 'Tackle', 'basePower': 40, 'accuracy': 100, 'category': 'Physical',
                'pp': 35, 'type': 'Normal', 'priority': 0, 'target': 'normal',
                'flags': {'contact': 1}, 'secondary': {'chance': 10, 'status': 'brn'}}},
            'abilities': {'overgrow': {'name': 'Overgrow', 'description': 'Boosts Grass moves.'}},
            'held_items': {'leftovers': {'name': 'Leftovers', 'description': 'Recovers HP every turn.'},
                           'pokeball': {'name': 'Poké Ball', 'isPokeball': True},
                           'unavailable': {'name': 'Unimplemented item'}},
        }
        metadata = {
            'version': 1,
            'moves': {'starburst': {'name': 'Starburst', 'category': 'Special', 'type': 'Psychic',
                'basePower': 90, 'accuracy': True, 'pp': 10, 'priority': 1,
                'flags': {'astral': 1, 'protect': 1}, 'weather': 'starfield',
                'secondary': {'chance': 30, 'volatileStatus': 'astraldaze'},
                'zMove': {'basePower': 180, 'effect': 'starblessing'},
                'customFields': {'energyCost': {'value': 0, 'description': 'Free while charged.'}}}},
            'abilities': {'astralward': {'name': 'Astral Ward', 'description': '<script>bad()</script>'}},
            'held_items': {'cobblemon:leftovers': {'description': 'Addon recovery effect.'}},
            'terms': {
                'flags': {'astral': {'name': 'Astral move', 'description': 'Uses Astral Ward rules.'}},
                'volatiles': {'astraldaze': {'name': 'Astral Daze', 'description': 'Stops healing.'}},
                'weathers': {'starfield': {'name': 'Starfield', 'description': 'Boosts Astral moves.'}},
                'zMoveEffects': {'starblessing': {'name': 'Star Blessing', 'description': 'Heals the user.'}},
                'customFields': {'energyCost': {'name': 'Energy cost'}},
            },
        }
        write_json(self.first, 'data/example/dex_dictionary/reference.json', metadata)
        write_json(self.first, 'data/example/tms/starburst.json', {'moveName': 'starburst'})
        write_json(self.second, 'data/example/dex_dictionary/override.json', {
            'moves': {'tackle': {'basePower': 0, 'priority': -7, 'flags': {}, 'secondary': None}}})
        self.canonical = patch('dictionary_data.canonical', side_effect=lambda root: (deepcopy(self.raw), {}))
        self.canonical.start()
        self.addCleanup(self.canonical.stop)
        self.catalog = AddonCatalog(self.project)
        self.ids = [a.id for a in self.catalog.addons]
        patcher = patch.object(dex, '_CATALOG', self.catalog)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = dex.app.test_client()

    def row(self, section, token, selected=None):
        return next(row for row in self.catalog.dictionary(selected)['sections'][section] if row['id'] == token)

    def test_dictionary_builds_without_compiling_species(self):
        with patch.object(self.catalog, 'dataset', side_effect=AssertionError('compiled species')):
            response = self.client.get('/dictionary?tab=moves')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Starburst', response.get_data(as_text=True))
        self.assertNotIn('Grass moves', response.get_data(as_text=True))
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertIn('Cookie', response.headers['Vary'])

    def test_species_links_and_dictionary_usage_open_exact_browse_filters(self):
        species = {'name': 'Bulbasaur', 'implemented': True, 'nationalPokedexNumber': 1,
                   'primaryType': 'grass', 'abilities': ['overgrow', 'h:astralward'],
                   'moves': ['tutor:tackle'], 'drops': {'amount': 1, 'entries': [
                       {'item': 'cobblemon:leftovers'}, {'item': 'minecraft:apple'}]}}
        write_json(self.first, 'data/example/species/bulbasaur.json', species)
        write_json(self.first, 'data/example/species/charmander.json', {
            **species, 'name': 'Charmander', 'nationalPokedexNumber': 4, 'abilities': ['blaze'],
            'moves': ['1:starburst'], 'drops': {'amount': 1, 'entries': [{'item': 'custom:apple'}]},
        })
        write_json(self.base, 'data/cobblemon/species/pikachu.json', {**species, 'name': 'Pikachu'})
        self.catalog.refresh()
        response = self.client.get('/dex/bulbasaur')
        self.assertEqual(response.status_code, 200)
        html = unescape(response.get_data(as_text=True))
        targets = {
            '/dictionary/moves/tackle': 'move=tackle',
            '/dictionary/abilities/overgrow': 'ability=overgrow',
            '/dictionary/abilities/astralward': 'ability=astralward',
            '/dictionary/held_items/cobblemon:leftovers': 'item=cobblemon:leftovers',
        }
        for url, query in targets.items():
            with self.subTest(url=url):
                self.assertIn(f'href="{url}"', html)
                detail = self.client.get(url)
                self.assertEqual(detail.status_code, 200)
                usage = re.search(r'class="share-btn dictionary-usage" href="([^"]+)"',
                                  unescape(detail.get_data(as_text=True))).group(1)
                self.assertIn(query, usage)
                self.assert_browse_usage(usage)
        ordinary_item = '/browse?item=minecraft:apple&include_forms=1'
        self.assertIn(f'href="{ordinary_item}"', html)
        self.assert_browse_usage(ordinary_item)

    def assert_browse_usage(self, url):
        with patch.object(dex, 'render_template', wraps=dex.render_template) as render:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([entry['species_id'] for entry in render.call_args.kwargs['entries']], ['bulbasaur'])

    def test_item_usage_covers_evolution_and_interaction_references(self):
        entry = dex.normalize_row({
            'species_name': 'Bulbasaur',
            'evolutions_json': json.dumps([{'requirements': [{'variant': 'held_item',
                'itemCondition': 'example:held_stone', '__item_itemCondition': {'item_id': 'example:held_stone'}}]}]),
            'interactions_json': json.dumps([{
                'inputs': [{'item_id': 'example:input'}, {'item_id': 'example:icon', 'condition_id': '#example:tag'}],
                'outputs': [{'kind': 'item', 'item_id': 'example:output'}],
            }]),
            'item_cosmetics_json': json.dumps([{'item_id': 'example:cosmetic'}]),
        }, {}, {})
        for item in ('held_stone', 'input', 'output', 'cosmetic', 'icon'):
            with self.subTest(item=item):
                with dex.app.test_request_context(f'/browse?item=example:{item}'):
                    filters = dex._parse_combo_filters(dex.request.args)
                    self.assertEqual(dex._entry_matches_combo_filters(entry, filters), item != 'icon')

    def test_disabled_addons_only_view_is_empty_without_loading_dictionary(self):
        self.client.put('/api/addons', json={'enabled': []})
        with patch.object(self.catalog, 'dictionary', side_effect=AssertionError('loaded dictionary')):
            response = self.client.get('/dictionary?tab=moves')
        self.assertIn('No matching entries', response.get_data(as_text=True))

    def test_all_view_includes_base_when_every_addon_is_disabled(self):
        self.client.put('/api/addons', json={'enabled': []})
        response = self.client.get('/dictionary?tab=moves&scope=all')
        self.assertIn('Tackle', response.get_data(as_text=True))
        self.assertNotIn('Starburst', response.get_data(as_text=True))

    def test_addon_only_filter_and_browser_selections_remain_independent(self):
        other = dex.app.test_client()
        self.client.put('/api/addons', json={'enabled': [self.ids[0]]})
        html = self.client.get('/dictionary?tab=moves').get_data(as_text=True)
        self.assertIn('Starburst', html)
        self.assertNotIn('>Tackle', html)
        self.assertIn('>Tackle', other.get('/dictionary?tab=moves').get_data(as_text=True))
        self.client.put('/api/addons', json={'enabled': []})
        self.assertNotIn('Starburst', self.client.get('/dictionary?tab=moves').get_data(as_text=True))

    def test_custom_mechanics_flags_z_effect_and_secondary_are_readable(self):
        row = self.row('moves', 'starburst')
        self.assertTrue(row['tm'])
        self.assertEqual(row['accuracy'], 'Always hits')
        self.assertEqual(row['z_power'], 180)
        self.assertEqual(row['max_power'], 130)
        self.assertIn('Astral move', [f['name'] for f in row['flags']])
        fields = {f['label']: f['value'] for f in row['fields']}
        self.assertIn('30% chance', fields['Secondary effect'])
        self.assertIn('Astral Daze. Stops healing.', fields['Secondary effect'])
        self.assertIn('Starfield. Boosts Astral moves.', fields['Effect'])
        self.assertIn('Star Blessing. Heals the user.', fields['Z-Move effect'])
        self.assertEqual(fields['Energy cost'], '0. Free while charged.')

    def test_companion_metadata_only_enriches_moves_already_loaded(self):
        companion = self.project/'addons/zz-definitions'
        write_json(companion, 'pack.mcmeta', {'pack': {'name': 'Definitions'}})
        write_json(companion, 'data/example/dex_dictionary/companion.json', {
            'patchExisting': True,
            'terms': {'customFields': {'duration': {'name': 'Effect duration'}}},
            'moves': {'starburst': {'customFields': {'duration': {'value': '5 turns',
                'description': 'Lasts longer with the matching item.'}}}},
        })
        self.catalog.refresh()
        definition_id = self.catalog.addons[-1].id
        together = self.row('moves', 'starburst', [self.ids[0], definition_id])
        fields = {field['label']: field['value'] for field in together['fields']}
        self.assertIn('Lasts longer', fields['Effect duration'])
        self.assertEqual(together['power'], 90)
        source_only = self.row('moves', 'starburst', [self.ids[0]])
        self.assertNotIn('Effect duration', [field['label'] for field in source_only['fields']])
        companion_only = self.catalog.dictionary([definition_id])['sections']['moves']
        self.assertNotIn('starburst', {row['id'] for row in companion_only})

    def test_partial_metadata_override_preserves_base_and_explicit_empty_values(self):
        row = self.row('moves', 'tackle')
        self.assertEqual(row['power'], 0)
        self.assertEqual(row['priority'], -7)
        self.assertEqual(row['type'], 'Normal')
        self.assertEqual(row['flags'], [])
        self.assertNotIn('Secondary effect', [f['label'] for f in row['fields']])
        self.assertEqual(self.row('moves', 'tackle', [])['power'], 40)

    def test_held_items_require_functional_definitions_and_have_icons(self):
        rows = self.catalog.dictionary()['sections']['held_items']
        self.assertEqual([r['id'] for r in rows], ['leftovers'])
        self.assertEqual(rows[0]['description'], 'Addon recovery effect.')
        self.assertTrue(rows[0]['icon_url'].startswith('/dictionary-icons/'))
        with patch.object(dex, 'BASE_DIR', self.project), patch.object(self.catalog, 'dataset', side_effect=AssertionError('compiled species')):
            response = self.client.get(rows[0]['icon_url'])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, self.icon)
        self.assertIn('no-store', response.headers['Cache-Control'])
        response.close()
        self.client.put('/api/addons', json={'enabled': []})
        self.assertEqual(self.client.get(rows[0]['icon_url']).status_code, 404)

    def test_configured_tm_and_overridden_tm_files(self):
        self.assertTrue(self.row('moves', 'tackle')['tm'])
        write_json(self.second, 'data/cobblemon/tms/tackle.json', {'moveName': 'starburst'})
        self.catalog.refresh()
        self.assertFalse(self.row('moves', 'tackle')['tm'])
        self.assertTrue(self.row('moves', 'starburst')['tm'])

    def test_visual_move_timelines_and_tm_recipes_are_not_definitions(self):
        write_json(self.first, 'data/example/action_effects/moves/tackle.json', {'timeline': []})
        write_json(self.first, 'data/example/recipe/tms/notamove.json', {'moveName': 'tackle'})
        self.catalog.refresh()
        row = self.row('moves', 'tackle', [self.ids[0]])
        self.assertEqual(row['type'], 'Normal')
        self.assertEqual(row['power'], 40)
        self.assertFalse(row['modified'])

    def test_metadata_escapes_html_and_searches_custom_effects(self):
        html = self.client.get('/dictionary?tab=abilities').get_data(as_text=True)
        self.assertIn('&lt;script&gt;bad()&lt;/script&gt;', html)
        self.assertNotIn('<script>bad()</script>', html)
        html = self.client.get('/dictionary?tab=moves&q=stops+healing').get_data(as_text=True)
        self.assertIn('Starburst', html)
        self.assertNotIn('>Tackle', html)

    def test_memory_and_disk_caches_reuse_selected_dictionary(self):
        first = self.catalog.dictionary([self.ids[0]])
        self.assertIs(first, self.catalog.dictionary([self.ids[0]]))
        fresh = AddonCatalog(self.project)
        with patch('dictionary_data.build_dictionary', side_effect=AssertionError('rebuilt cache')):
            second = fresh.dictionary([self.ids[0]])
        self.assertEqual(second['sections'], first['sections'])
        self.assertEqual(second['resources'], first['resources'])

    def test_pagination_keeps_search_scope_and_tab_and_clamps_invalid_pages(self):
        self.raw['moves'].update({f'reference{i}': {'name': f'Reference {i:02}', 'description': 'Paged move'}
                                  for i in range(61)})
        with patch.object(dex, 'render_template', wraps=dex.render_template) as render:
            response = self.client.get('/dictionary?tab=moves&scope=all&q=reference&page=999')
        self.assertEqual(response.status_code, 200)
        context = render.call_args.kwargs
        self.assertEqual(context['page'], 2)
        self.assertEqual(len(context['entries']), 11)
        self.assertEqual(context['total'], 61)
        self.assertIn('scope=all', context['prev_page_url'])
        self.assertIn('q=reference', context['prev_page_url'])
        self.assertIn('tab=moves', context['prev_page_url'])
        self.assertFalse(context['next_page_url'])

    def test_malformed_metadata_is_reported_without_breaking_page(self):
        write_json(self.second, 'data/example/dex_dictionary/bad.json', {'terms': []})
        self.catalog.refresh()
        html = self.client.get('/dictionary?tab=moves').get_data(as_text=True)
        self.assertIn('cannot read', html)
        self.assertIn('Starburst', html)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required to read custom scripts')
    def test_nested_mega_showdown_definitions_and_battle_functions(self):
        (self.second/'data/example/dex_dictionary/override.json').unlink()
        scripts = self.second/'data/example/mega_showdown/showdown'
        (scripts/'abilities').mkdir(parents=True)
        (scripts/'moves').mkdir()
        (scripts/'abilities/guard.js').write_text('{name:"Guard", flags:{breakable:1}, onHit(){throw new Error("must not run")}}')
        (scripts/'moves/tackle.js').write_text('{name:"Replacement", basePower:75, type:"Rock", category:"Physical", flags:{}}')
        self.catalog.refresh()
        self.assertEqual(self.row('abilities', 'guard')['name'], 'Guard')
        self.assertEqual(self.row('moves', 'tackle')['power'], 75)
        self.assertEqual(self.row('moves', 'tackle')['flags'], [])


class MovePowerTests(unittest.TestCase):
    def test_default_z_and_max_power_and_explicit_overrides(self):
        move = {'category': 'Special', 'type': 'Fire', 'basePower': 90}
        self.assertEqual(move_powers(move, 'flamethrower'), (175, 130))
        self.assertEqual(move_powers({**move, 'type': 'Fighting'}, 'test'), (175, 90))
        self.assertEqual(move_powers({**move, 'basePower': 25, 'multihit': [2, 5]}, 'test'), (140, 90))
        self.assertEqual(move_powers({**move, 'basePower': 0}, 'test'), (100, 100))
        self.assertEqual(move_powers({**move, 'zMove': {'basePower': 222}, 'maxMove': {'basePower': 180}}, 'test'), (222, 180))
        self.assertEqual(move_powers({**move, 'category': 'Status'}, 'test'), ('-', '-'))
        self.assertEqual(move_powers(move, 'struggle'), ('-', '-'))


if __name__ == '__main__':
    unittest.main()
