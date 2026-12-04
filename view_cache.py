"""Versioned local caches for prepared entries and browse choices.

Marshal preserves shared built-in containers and sets without executing cached
Python code. Files are generated locally under the private application state.
"""
import hashlib
from functools import lru_cache
import marshal
import mmap
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

MOVE_FIELDS = ('moves_level_items', 'moves_tm_items', 'moves_egg_items',
               'moves_tutor_items', 'moves_other_items')


@lru_cache(maxsize=1)
def _signature():
    digest = hashlib.sha256(f'prepared-views-v1:{sys.implementation.cache_tag}'.encode())
    for name in ('app.py', 'view_cache.py', 'evolution_requirements.py', 'resource_names.py'):
        digest.update(Path(__file__).with_name(name).read_bytes())
    return digest.hexdigest()


def cache_path(project, dataset_key):
    return project / 'data/views' / f'{dataset_key}-{_signature()}.cache'


def load_views(project, dataset_key, freeze_move):
    try:
        with cache_path(project, dataset_key).open('rb') as stream:
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as contents:
                entries, choices = marshal.loads(contents)
        if not isinstance(entries, list) or not isinstance(choices, tuple) or len(choices) != 2:
            return None
        shared = {}
        for entry in entries:
            for field in MOVE_FIELDS:
                records = entry.get(field, [])
                for index, record in enumerate(records):
                    identity = id(record)
                    if identity not in shared:
                        shared[identity] = freeze_move(record)
                    records[index] = shared[identity]
        return entries, choices
    except (OSError, EOFError, ValueError, TypeError, AttributeError):
        return None


def save_views(project, dataset_key, entries, choices):
    # The in-memory move records are a read-only dict subclass. Store plain
    # dictionaries with shared references, restoring immutability on loading.
    shared = {}
    stored = []
    for entry in entries:
        copy = dict(entry)
        for field in MOVE_FIELDS:
            records = []
            for record in entry.get(field, []):
                identity = id(record)
                if identity not in shared:
                    shared[identity] = dict(record)
                records.append(shared[identity])
            copy[field] = records
        stored.append(copy)
    output = cache_path(project, dataset_key)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=output.parent, suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            marshal.dump((stored, choices), stream, 4)
        temporary.replace(output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
