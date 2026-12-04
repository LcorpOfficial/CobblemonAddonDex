"""Prepare bounded addon combinations sequentially before starting the site."""
import argparse
import gc
from itertools import combinations

import app as dex
from addon_data import AddonCatalog, sync_source
from item_cache import prebuild_dictionary_icons
from model_cache import prebuild_models


def selections(catalog, limit=16):
    if limit < 1:
        raise ValueError('Selection limit must be positive.')
    ids = catalog.selection()
    count = 2 ** len(ids)
    if count > limit:
        return [ids], count
    return [choice for size in range(len(ids), -1, -1)
            for choice in combinations(ids, size)], count


def _prepare_selection(catalog, selected, *, media, report):
    dataset = catalog.dataset(selected)
    entries = dex._prepare_dataset(dataset)
    report(f'Prepared {len(entries)} entries and browse choices.')
    dictionary = catalog.dictionary(selected)
    report(f"Prepared {sum(map(len, dictionary['sections'].values()))} dictionary entries.")
    if media:
        def icons(done, total, built):
            report(f'Preparing dictionary icons: {done}/{total} ready ({built} generated).')

        def models(done, total, built):
            report(f'Preparing models: {done}/{total} ready ({built} generated).')

        prebuild_dictionary_icons(dictionary, catalog.vanilla,
                                  catalog.project/'data/item-icons', progress=icons)
        prebuild_models(dataset, catalog.project/'data/models', progress=models)


def prebuild_selections(catalog, *, limit=16, media=True, report=print):
    if not dex.SITE_CONFIG.allow_addon_selection:
        choices = [catalog.selection()]
        report('Addon selection is disabled; preparing all installed addons only.')
    else:
        choices, count = selections(catalog, limit)
        if count > limit:
            report(f'{count} combinations exceed the limit of {limit}; preparing the default selection only.')
        else:
            report(f'Preparing all {count} addon combinations on disk.')
    previous = dex._CATALOG
    dex._CATALOG = catalog
    try:
        for number, selected in enumerate(choices, 1):
            report(f'Selection {number}/{len(choices)}: {len(selected)} addons enabled.')
            try:
                _prepare_selection(catalog, selected, media=media, report=report)
            finally:
                # This is an offline build: release each selection before the
                # next one rather than filling the web process's RAM cache.
                dex._DATASET_ENTRIES.clear()
                dex._BROWSE_CHOICES.clear()
                catalog.combinations.clear()
                catalog.dictionaries.clear()
                gc.collect()
    finally:
        dex._CATALOG = previous
    return len(choices)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sync-source', action='store_true')
    parser.add_argument('--selection-limit', type=int, default=16)
    args = parser.parse_args()
    if args.selection_limit < 1:
        parser.error('--selection-limit must be positive')
    if args.sync_source:
        sync_source()
    prebuild_selections(AddonCatalog(), limit=args.selection_limit,
                        report=lambda message: print(message, flush=True))
