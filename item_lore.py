"""Read item lore as translated plain text, without rendering game formatting."""
import json
import re


_LANG = re.compile(r"""<lang:(?:'([^']*)'|"([^"]*)"|([^>]*))>""", re.I)
_FORMAT_ARGUMENT = re.compile(r'%(?:(\d+)\$)?s|%%')
_DEFINITION = re.compile(
    r'data/([^/]+)/(?:filament/(?:item|block|decoration)|items?)/(.+)\.json$')
_ITEM_ID = re.compile(r'[a-z0-9_.-]+:[a-z0-9_./-]+')


def _translated(key, arguments, fallback, translations, used, depth):
    used.add(key)
    value = translations.get(key, fallback if isinstance(fallback, str) else key)
    text = _plain(value, translations, used, depth + 1)
    index = 0

    def substitute(match):
        nonlocal index
        if match[0] == '%%':
            return '%'
        position = int(match[1]) - 1 if match[1] else index
        if not match[1]:
            index += 1
        return arguments[position] if 0 <= position < len(arguments) else match[0]

    return _FORMAT_ARGUMENT.sub(substitute, text)


def _plain(value, translations, used, depth=0):
    if depth > 16:
        return ''
    if isinstance(value, list):
        # A component array is concatenated; the outer lore list holds lines.
        return ''.join(_plain(part, translations, used, depth + 1) for part in value)
    if isinstance(value, dict):
        if isinstance(value.get('translate'), str):
            arguments = value.get('with', [])
            arguments = arguments if isinstance(arguments, list) else []
            text = _translated(value['translate'],
                [_plain(arg, translations, used, depth + 1) for arg in arguments],
                value.get('fallback'), translations, used, depth)
        else:
            text = _plain(value.get('text', ''), translations, used, depth + 1)
        return text + _plain(value.get('extra', []), translations, used, depth + 1)
    if not isinstance(value, str):
        return ''
    stripped = value.strip()
    if stripped.startswith(('{', '[', '"')):
        try:
            parsed = json.loads(stripped)
        except (ValueError, RecursionError):
            pass
        else:
            return _plain(parsed, translations, used, depth + 1)
    if value in translations:
        return _translated(value, [], None, translations, used, depth)
    value = _LANG.sub(lambda match: _translated(
        next(group for group in match.groups() if group is not None).strip(),
        [], None, translations, used, depth), value)
    value = re.sub(r'<(?:br\s*/?|newline)>', '\n', value, flags=re.I)
    value = re.sub(r'</?[a-zA-Z#!][^>\n]*>', '', value)
    return re.sub(r'§(?:#[0-9a-f]{6}|[0-9a-fk-orx])', '', value, flags=re.I)


def lore_description(payload, translations, *, used_keys=None):
    """Prefer vanilla lore components, then properties/direct/legacy lore."""
    if not isinstance(payload, dict):
        return ''
    components = payload.get('components', {})
    properties = payload.get('properties', {})
    tag = payload.get('tag', {})
    display = tag.get('display', {}) if isinstance(tag, dict) else {}
    candidates = []
    if isinstance(components, dict):
        candidates.extend(components[key] for key in ('minecraft:lore', 'lore') if key in components)
    if isinstance(properties, dict):
        candidates.append(properties.get('lore'))
    candidates.append(payload.get('lore'))
    if isinstance(display, dict):
        candidates.append(display.get('Lore'))
    used = used_keys if used_keys is not None else set()
    for value in candidates:
        lines = value if isinstance(value, list) else [value]
        text = '\n'.join(_plain(line, translations, used).strip() for line in lines)
        text = re.sub(r'[ \t]+', ' ', text).strip()
        if text:
            return text
    return ''


def text_content(value, translations):
    return _plain(value, translations, set()).strip()


def item_definitions(resource_layers, warnings):
    """Overlay files first, then let later packs win duplicate item IDs."""
    resources = {}
    for priority, layer in enumerate(resource_layers):
        for path, content in layer.items():
            if _DEFINITION.fullmatch(path):
                resources[path] = (priority, content)
    definitions = {}
    for path, (_priority, content) in sorted(resources.items(), key=lambda entry: (entry[1][0], entry[0])):
        match = _DEFINITION.fullmatch(path)
        try:
            payload = json.loads(content)
            if not isinstance(payload, dict):
                raise ValueError('expected an object')
        except (ValueError, UnicodeError):
            warnings.append(f'Cannot read item definition: {path}')
            continue
        item = payload.get('id', f'{match[1]}:{match[2]}')
        if isinstance(item, str) and _ITEM_ID.fullmatch(item) and '..' not in item:
            definitions[item] = (payload, path)
    return definitions
