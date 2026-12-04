"""Read mod identities without loading mod code or bundled dependency metadata."""
from dataclasses import dataclass
import json
from pathlib import PurePosixPath
import re
import tomllib


_FILES = {'meta-inf/neoforge.mods.toml': 0, 'meta-inf/mods.toml': 1,
          'fabric.mod.json': 2, 'quilt.mod.json': 3}
_MOD_ID = re.compile(r'[a-z][a-z0-9_.-]{1,63}')


def metadata_file(path):
    path = path.replace('\\', '/').lower()
    return next((name for name in _FILES if path == name or path.endswith('/'+name)), None)


def _icon_paths(value):
    if isinstance(value, dict):
        value = [path for _size, path in sorted(value.items(),
            key=lambda item: int(item[0]) if str(item[0]).isdigit() else -1, reverse=True)]
    elif isinstance(value, str):
        value = [value]
    else:
        return []
    paths = []
    for path in value:
        if not isinstance(path, str):
            continue
        path = path.replace('\\', '/')
        if path.startswith('/') or ':' in path or '..' in PurePosixPath(path).parts:
            continue
        normalized = str(PurePosixPath(path)).lower()
        if normalized.endswith('.png') and normalized not in paths:
            paths.append(normalized)
    return paths


@dataclass(frozen=True)
class ModIdentity:
    ids: tuple[str, ...]
    names: tuple[str, ...]
    scope: str
    icons: tuple[str, ...]
    priority: tuple


def read_mod_identity(path, content):
    kind = metadata_file(path)
    if kind is None:
        return None
    path = path.replace('\\', '/').lower()
    scope = path[:-len(kind)].rstrip('/')
    entries = []
    icons = []
    if kind.endswith('.toml'):
        document = tomllib.loads(content.decode('utf-8-sig'))
        mods = document.get('mods', [])
        for mod in mods if isinstance(mods, list) else []:
            if isinstance(mod, dict):
                entries.append((mod.get('modId'), mod.get('displayName')))
                icons.extend(_icon_paths(mod.get('logoFile', document.get('logoFile'))))
    else:
        document = json.loads(content)
        if not isinstance(document, dict):
            raise ValueError('expected a mod metadata object')
        if kind == 'quilt.mod.json':
            loader = document.get('quilt_loader', {})
            if not isinstance(loader, dict):
                raise ValueError('expected quilt_loader to be an object')
            metadata = loader.get('metadata', {})
            metadata = metadata if isinstance(metadata, dict) else {}
            entries.append((loader.get('id'), metadata.get('name')))
            icons.extend(_icon_paths(metadata.get('icon')))
        else:
            entries.append((document.get('id'), document.get('name')))
            icons.extend(_icon_paths(document.get('icon')))
    ids, names = [], []
    for mod_id, name in entries:
        if not isinstance(mod_id, str) or not _MOD_ID.fullmatch(mod_id) or mod_id in ids:
            continue
        ids.append(mod_id)
        names.append(name.strip() if isinstance(name, str) and name.strip() and not name.lstrip().startswith('$') else mod_id)
    if not ids:
        return None
    for mod_id in ids:
        icons.extend([f'assets/{mod_id}/icon.png', f'assets/{mod_id}/logo.png'])
    icons.append('icon.png')
    return ModIdentity(tuple(ids), tuple(names), scope, tuple(dict.fromkeys(icons)),
        (scope.count('/')+scope.count('!'), scope.count('!'), _FILES[kind], path))
