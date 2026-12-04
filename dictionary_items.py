"""Small species/form references for item cards, independent of dex builds."""
import json
from pathlib import PurePosixPath
import re


def _key(value):
    return re.sub(r'[^a-z0-9]', '', str(value).casefold())


def species_references(layers):
    records = {}
    for layer in layers:
        additions = []
        for path, content in sorted(layer.resources.items()):
            match = re.fullmatch(r'data/[^/]+/(species|species_additions)/(.+)\.json', path)
            if not match:
                continue
            try:
                value = json.loads(content)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(value, dict):
                continue
            if match[1] == 'species_additions':
                additions.append(value)
            else:
                species = PurePosixPath(match[2]).name
                forms = value.get('forms', [])
                forms = forms if isinstance(forms, list) else []
                records[species] = {
                    'name': value.get('name', species),
                    'implemented': value.get('implemented', True),
                    'forms': {form['name']: form for form in forms
                              if isinstance(form, dict) and isinstance(form.get('name'), str)}}
        for value in additions:
            target = str(value.get('target', '')).split(':')[-1].split('/')[-1]
            if target not in records:
                continue
            if 'implemented' in value:
                records[target]['implemented'] = value['implemented']
            forms = value.get('forms')
            if isinstance(forms, list):
                for form in forms:
                    if isinstance(form, dict) and isinstance(form.get('name'), str):
                        records[target]['forms'][form['name']] = form
    index = {}
    for species, record in records.items():
        if record['implemented'] is False:
            continue
        slug = re.sub(r'[^a-z0-9]+', '-', species.lower()).strip('-')
        base = {'species_slug': slug, 'form': 'Base'}
        for name in (species, record['name']):
            index[_key(name)] = base
            for suffix in ('Base', 'Normal'):
                index[_key(f'{name}-{suffix}')] = base
        for name, form in record['forms'].items():
            if form.get('implemented') is False:
                continue
            reference = {'species_slug': slug, 'form': name}
            for prefix in (species, record['name']):
                index[_key(f'{prefix}-{name}')] = reference
            if isinstance(form.get('showdownId'), str):
                index[_key(form['showdownId'])] = reference
    return index


def item_reference_parts(payload, index):
    """Retain punctuation and link only targets actually present in the packs."""
    def reference(value):
        text = str(value)
        return {'text': text, **index.get(_key(text), {})}

    result = {}
    for key, label in [('megaEvolves', 'Mega Evolution user'), ('megaStone', 'Mega Evolution'),
                       ('itemUser', 'Usable by')]:
        value = payload.get(key)
        parts = []
        if isinstance(value, dict):
            for source, target in value.items():
                if parts:
                    parts.append({'text': '; '})
                parts.extend([reference(source), {'text': ': '}, reference(target)])
        elif isinstance(value, list):
            for target in value:
                if parts:
                    parts.append({'text': ', '})
                parts.append(reference(target))
        elif isinstance(value, str):
            parts.append(reference(value))
        if parts:
            result[label] = parts
    return result
