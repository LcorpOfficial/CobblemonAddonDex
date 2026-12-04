import unittest
from unittest.mock import patch

import app as dex
import generate_website_dex_csv as generator
import test_addons


class TranslationLookupTests(unittest.TestCase):
    def test_index_preserves_exact_spelling_and_first_case_insensitive_match(self):
        translations = generator.TranslationIndex({'Move.Name': 'First', 'move.name': 'Exact'})
        self.assertEqual(generator._translate_key('move.name', translations), 'Exact')
        self.assertEqual(generator._translate_key('MOVE.NAME', translations), 'First')
        self.assertEqual(generator._translate_key('missing', translations), '')

    def test_fallback_and_missing_keys_do_not_scan_translation_dictionary(self):
        translations = generator.TranslationIndex({'Move.Name': 'Name'})
        with patch.object(translations, 'items', side_effect=AssertionError('lookup must use the index')):
            self.assertEqual(generator._translate_key('MOVE.NAME', translations), 'Name')
            for number in range(100):
                self.assertEqual(generator._translate_key(f'missing.{number}', translations), '')

    def test_translation_indexes_do_not_mix_addon_selections(self):
        first = generator.TranslationIndex({'Move.Name': 'First'})
        second = generator.TranslationIndex({'Move.Name': 'Second'})
        self.assertEqual(generator._translate_key('MOVE.NAME', first), 'First')
        self.assertEqual(generator._translate_key('MOVE.NAME', second), 'Second')


class SearchPreparationTests(unittest.TestCase):
    def test_generator_reuses_unchanged_learnsets_and_returns_independent_results(self):
        generator._cached_extracted_moves.cache_clear()
        first = generator._extract_moves_grouped({'name': 'First', 'moves': ['1:tackle']})
        before = generator._cached_extracted_moves.cache_info()
        second = generator._extract_moves_grouped({'name': 'Other', 'moves': ['1:tackle']})
        self.assertEqual(generator._cached_extracted_moves.cache_info().misses, before.misses)
        self.assertEqual(first, second)
        first['moves'] = 'changed'
        self.assertNotEqual(generator._extract_moves_grouped({'moves': ['1:tackle']})['moves'], 'changed')

    def test_search_scopes_reuse_only_identical_content(self):
        self.assertIs(dex._build_search_scope(['Tackle', 'level']), dex._build_search_scope(['Tackle', 'level']))
        first = dex._build_search_scope(['First Name', 'level'])
        second = dex._build_search_scope(['Second Name', 'level'])
        self.assertIn('first', first['tokens'])
        self.assertNotIn('first', second['tokens'])

    def test_standalone_normalization_still_prepares_search(self):
        entry = dex.normalize_row({'species_name': 'Bulbasaur', 'type_1': 'grass'}, {}, {})
        self.assertIn('bulbasaur', entry['_search']['name']['tokens'])

    def test_search_normalization_preserves_values_accepted_before_caching(self):
        self.assertEqual(dex._normalize_search_text('Mr. Mime'), 'mr mime')
        self.assertEqual(dex._compact_search_text('Mr. Mime'), 'mrmime')
        self.assertEqual(dex._normalize_search_text(None), '')
        self.assertEqual(dex._normalize_search_text(['Fire', 'Water']), 'fire water')

    def test_cached_row_lookup_preserves_compact_aliases(self):
        row = dex._RowLookup({'Ride Seats': '2', 'ride_styles_json': 'air/flight'})
        self.assertEqual(dex._row_value(row, ['ride_seats']), '2')
        self.assertEqual(dex._row_value(row, ['ride_styles_json']), 'air/flight')

    def test_dataset_prepares_each_entry_search_index_once(self):
        # Reuse the realistic two-addon fixture without registering its tests a
        # second time in this module.
        fixture = test_addons.AddonTests()
        fixture.setUp()
        try:
            with dex.app.test_request_context('/browse'), patch.object(
                dex, '_prepare_search_cache', wraps=dex._prepare_search_cache
            ) as prepare:
                entries = dex.load_entries(include_base=True)
            self.assertEqual(prepare.call_count, len(entries))
            self.assertTrue(all('_search' in entry for entry in entries))
        finally:
            fixture.doCleanups()

    def test_learnset_cache_tracks_relevant_metadata_changes(self):
        raw = '[{"move":"tackle","level":"1"}]'
        first = dex._parse_moves_list(raw, {'tackle': {'name': 'Tackle', 'power': '40'}})
        other = dex._parse_moves_list(raw, {'tackle': {'name': 'New Tackle', 'power': '80'}})
        self.assertEqual(first[0]['display_name'], 'Tackle')
        self.assertEqual(other[0]['display_name'], 'New Tackle')
        self.assertEqual(other[0]['power'], '80')
        first[0]['level'] = 'changed'
        self.assertEqual(dex._parse_moves_list(raw, {'tackle': {'name': 'Tackle', 'power': '40'}})[0]['level'], '1')

    def test_unrelated_move_changes_reuse_learnset_cache(self):
        raw = '[{"move":"tackle","level":"1"}]'
        dex._cached_moves_list.cache_clear()
        dex._parse_moves_list(raw, {'tackle': {'name': 'Tackle'}, 'custom': {'name': 'First'}})
        before = dex._cached_moves_list.cache_info()
        dex._parse_moves_list(raw, {'tackle': {'name': 'Tackle'}, 'custom': {'name': 'Second'}})
        self.assertEqual(dex._cached_moves_list.cache_info().misses, before.misses)

    def test_search_parts_are_shared_between_different_read_only_scopes(self):
        first = dex._build_search_scope(['Tackle', 'level'])
        second = dex._build_search_scope(['Tackle', 'tm'])
        self.assertIs(first['parts'][0], second['parts'][0])
        self.assertIn('level', first['tokens'])
        self.assertNotIn('level', second['tokens'])
        self.assertEqual(dex._search_score('tackle', first), dex._search_score('tackle', second))

    def test_different_learnsets_share_move_details_but_return_independent_records(self):
        dex._cached_moves_list.cache_clear()
        dex._cached_move_details.cache_clear()
        index = {'tackle': {'name': 'Tackle', 'power': '40'}, 'growl': {'name': 'Growl'}}
        first = dex._parse_moves_list('[{"move":"tackle","level":"1"}]', index)
        before = dex._cached_move_details.cache_info()
        second = dex._parse_moves_list('[{"move":"tackle","level":"1"},{"move":"growl","level":"2"}]', index)
        self.assertEqual(dex._cached_move_details.cache_info().misses, before.misses + 1)
        first[0]['power'] = '999'
        self.assertEqual(second[0]['power'], '40')
        changed = dex._parse_moves_list('[{"move":"tackle","level":"1"}]',
                                        {'tackle': {'name': 'Custom Tackle', 'power': '80'}})
        self.assertEqual(changed[0]['display_name'], 'Custom Tackle')
        self.assertEqual(changed[0]['power'], '80')
        self.assertEqual(second[0]['display_name'], 'Tackle')

    def test_interned_move_details_preserve_prefixed_move_whitespace_handling(self):
        moves = dex._parse_moves_list('[{"move":"tm: tackle","level":" 1 "}]',
                                      {'tackle': {'name': ' '}})
        self.assertEqual(moves[0]['display_name'], 'tackle')
        self.assertEqual(moves[0]['learn_method'], 'tm')
        self.assertEqual(moves[0]['level'], '1')


if __name__ == '__main__':
    unittest.main()
