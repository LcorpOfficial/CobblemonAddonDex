"""Selection-aware battle reference data, independent of the species compiler."""
from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
import hashlib
import json
from pathlib import PurePosixPath
import re

import generate_website_dex_csv as generator
from item_lore import item_definitions, lore_description
from dictionary_items import item_reference_parts, species_references
from item_recipes import build_recipes

SECTIONS = ('held_items', 'abilities', 'moves')
EXPORTS = {'moves': 'Moves', 'abilities': 'Abilities', 'held_items': 'Items'}
FLAG_LABELS = {
    'contact': 'Makes contact', 'protect': 'Blocked by Protect', 'mirror': 'Copyable by Mirror Move',
    'sound': 'Sound move', 'punch': 'Punching move', 'bite': 'Biting move', 'bullet': 'Ball or bomb move',
    'pulse': 'Pulse move', 'wind': 'Wind move', 'powder': 'Powder move', 'slicing': 'Slicing move',
    'authentic': 'Bypasses Substitute', 'bypasssub': 'Bypasses Substitute', 'defrost': 'Thaws the user',
    'gravity': 'Unusable during Gravity', 'dance': 'Dance move', 'distance': 'Can hit distant targets',
    'heal': 'Blocked by Heal Block', 'metronome': 'Selectable by Metronome', 'nonsky': 'Unusable in Sky Battles',
    'allyanim': 'Plays animation on allies', 'failencore': 'Cannot be locked by Encore',
    'failmefirst': 'Not selectable by Me First', 'failcopycat': 'Not selectable by Copycat',
    'failmimic': 'Not copyable by Mimic', 'nosleeptalk': 'Not selectable by Sleep Talk',
    'nosketch': 'Not copyable by Sketch', 'noassist': 'Not selectable by Assist',
    'failinstruct': 'Cannot be repeated by Instruct', 'mustpressure': 'Affected by Pressure',
    'charge': 'Charging move', 'recharge': 'Requires a recharge turn', 'futuremove': 'Delayed attack',
    'pledgecombo': 'Pledge combination move', 'reflectable': 'Reflectable by Magic Coat or Magic Bounce',
    'snatch': 'Stealable by Snatch', 'minimize': 'Deals double damage against Minimize',
    'noparentalbond': 'Cannot hit twice with Parental Bond', 'cantusetwice': 'Cannot be used twice in a row',
    'breakable': 'Can be bypassed by Mold Breaker', 'cantsuppress': 'Cannot be suppressed',
    'notrace': 'Cannot be copied by Trace', 'noreceiver': 'Cannot be inherited by Receiver',
    'noentrain': 'Cannot be passed by Entrainment', 'cantchange': 'Cannot be replaced',
    'notransform': 'Cannot be copied by Transform', 'failskillswap': 'Cannot be swapped by Skill Swap',
    'norealm': 'Cannot be copied by Role Play', 'noroleplay': 'Cannot be copied by Role Play',
    'nogastroacid': 'Cannot be suppressed by Gastro Acid',
}
Z_EFFECTS = {
    'clearnegativeboost': 'Resets the user’s lowered stat stages',
    'crit2': 'Raises the user’s critical-hit ratio by two stages',
    'heal': 'Fully restores the user’s HP',
    'healreplacement': 'Fully restores the replacement Pokémon’s HP',
    'redirect': 'Draws opposing attacks to the user for this turn',
    'curse': 'Ghost users fully restore HP; other users gain one Attack stage',
}
STAT_NAMES = {'atk': 'Attack', 'def': 'Defense', 'spa': 'Sp. Attack', 'spd': 'Sp. Defense',
              'spe': 'Speed', 'accuracy': 'Accuracy', 'evasion': 'Evasion', 'hp': 'HP'}
TARGETS = {
    'normal': 'One adjacent Pokémon', 'self': 'User', 'adjacentAlly': 'One adjacent ally',
    'adjacentAllyOrSelf': 'User or adjacent ally', 'adjacentFoe': 'One adjacent opponent',
    'all': 'Entire field', 'allAdjacent': 'All adjacent Pokémon', 'allAdjacentFoes': 'All adjacent opponents',
    'allies': 'All active allies', 'allySide': 'User’s side', 'allyTeam': 'User’s team',
    'foeSide': 'Opposing side', 'any': 'Any other active Pokémon',
    'randomNormal': 'Random adjacent opponent', 'scripted': 'Determined by the move’s effect',
}
STANDARD_TERMS = {
    'statuses': {'brn': 'Burn', 'par': 'Paralysis', 'psn': 'Poison', 'tox': 'Bad poison',
                 'slp': 'Sleep', 'frz': 'Freeze', 'fnt': 'Fainting'},
    'volatiles': {'flinch': 'Flinch', 'confusion': 'Confusion', 'leechseed': 'Leech Seed',
                  'partiallytrapped': 'Binding', 'mustrecharge': 'Recharging', 'lockedmove': 'Move lock',
                  'substitute': 'Substitute', 'focusenergy': 'Focus Energy', 'aquaring': 'Aqua Ring',
                  'perishsong': 'Perish Song', 'gastroacid': 'Ability suppression'},
    'weathers': {'raindance': 'Rain', 'sunnyday': 'Harsh sunlight', 'sandstorm': 'Sandstorm',
                 'snow': 'Snow', 'hail': 'Hail', 'primordialsea': 'Heavy rain',
                 'desolateland': 'Extremely harsh sunlight', 'deltastream': 'Strong winds'},
    'terrains': {name+'terrain': name.title()+' Terrain' for name in ('electric', 'grassy', 'misty', 'psychic')},
    'pseudoWeathers': {'trickroom': 'Trick Room', 'magicroom': 'Magic Room', 'wonderroom': 'Wonder Room'},
    'flags': FLAG_LABELS, 'zMoveEffects': Z_EFFECTS, 'targets': TARGETS,
}


def ident(value):
    return re.sub(r'[^a-z0-9]', '', str(value).split(':')[-1].lower())


def friendly(value):
    value = re.sub(r'([a-z])([A-Z])', r'\1 \2', str(value))
    return value.replace('_', ' ').replace('-', ' ').strip().capitalize()


def merge(base, patch):
    result = deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def overlay(base, patch):
    """A specified field replaces its previous value, including empty objects."""
    return {**deepcopy(base), **deepcopy(patch)}


def move_powers(payload, token):
    """Showdown's defaults are calculated by Dex, not stored on most moves.

    https://github.com/smogon/pokemon-showdown/blob/master/sim/dex-moves.ts
    Explicit addon values take precedence over the standard conversion tables.
    """
    z = payload.get('zMove')
    maximum = payload.get('maxMove')
    z_power = z.get('basePower', '-') if isinstance(z, dict) else '-'
    max_power = maximum.get('basePower', '-') if isinstance(maximum, dict) else '-'
    if str(payload.get('category', '')).lower() not in {'physical', 'special'} or token == 'struggle' or payload.get('isZ') or payload.get('isMax'):
        return z_power, max_power
    try:
        power = float(payload.get('basePower', payload.get('power', 0)))
    except (TypeError, ValueError):
        return z_power, max_power
    if z is None:
        z_base = power * (3 if isinstance(payload.get('multihit'), list) else 1)
        z_power = next((result for minimum, result in [(140, 200), (130, 195), (120, 190),
            (110, 185), (100, 180), (90, 175), (80, 160), (70, 140), (60, 120)] if z_base >= minimum), 100)
    if maximum is None:
        if not power:
            max_power = 100
        else:
            thresholds = [(150, 100), (110, 95), (75, 90), (65, 85), (55, 80), (45, 75), (0, 70)] if payload.get('type') in {'Fighting', 'Poison'} else [
                (150, 150), (110, 140), (75, 130), (65, 120), (55, 110), (45, 100), (0, 90)]
            max_power = next((result for minimum, result in thresholds if power >= minimum), 100)
    return z_power, max_power


def term(terms, group, value, *, detail=False):
    value = str(value)
    entry = terms.get(group, {}).get(value, terms.get(group, {}).get(ident(value)))
    if entry is None:
        entry = STANDARD_TERMS.get(group, {}).get(value)
    if isinstance(entry, dict):
        name = entry.get('name') or friendly(value)
        return f"{name}. {entry['description']}" if detail and entry.get('description') else name
    return str(entry or friendly(value))


def boosts_text(boosts):
    if not isinstance(boosts, dict):
        return ''
    return ', '.join(f"{STAT_NAMES.get(stat, friendly(stat))} {amount:+g} stage{'s' if abs(amount) != 1 else ''}"
                     for stat, amount in boosts.items() if isinstance(amount, (int, float)) and not isinstance(amount, bool))


def effect_text(effect, terms, actor='Target'):
    if not isinstance(effect, dict):
        return ''
    parts = []
    if effect.get('boosts'):
        parts.append(f"{actor}: {boosts_text(effect['boosts'])}")
    for field, group, verb in (
        ('status', 'statuses', f'{actor}: inflicts'), ('volatileStatus', 'volatiles', f'{actor}: applies'),
        ('weather', 'weathers', 'Sets weather:'), ('terrain', 'terrains', 'Sets terrain:'),
        ('sideCondition', 'sideConditions', 'Applies side condition:'),
        ('slotCondition', 'slotConditions', 'Applies slot condition:'),
        ('pseudoWeather', 'pseudoWeathers', 'Applies field effect:'),
    ):
        if effect.get(field):
            parts.append(f"{verb} {term(terms, group, effect[field], detail=True)}")
    if effect.get('self'):
        parts.append(effect_text(effect['self'], terms, 'User'))
    if effect.get('heal'):
        parts.append(f'{actor}: restores {fraction(effect["heal"])} of maximum HP')
    if effect.get('description'):
        parts.append(str(effect['description']))
    if not parts:
        parts.append('Effect defined by battle script')
    chance = effect.get('chance')
    return (f'{chance}% chance. ' if chance is not None else '') + '; '.join(filter(None, parts))


def fraction(value):
    if isinstance(value, (list, tuple)) and len(value) == 2 and value[1]:
        return f'{100*value[0]/value[1]:g}%'
    return str(value)


def display_value(value):
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    if isinstance(value, (dict, list)):
        return '; '.join(f'{friendly(k)}: {display_value(v)}' for k, v in value.items()) if isinstance(value, dict) else ', '.join(map(display_value, value))
    return 'None' if value is None else str(value)


def details(payload, section, terms):
    fields = []
    def add(label, value):
        if value is not None and value != '' and value != []:
            fields.append({'label': label, 'value': display_value(value)})
    if section == 'moves':
        add('Target', term(terms, 'targets', payload['target']) if payload.get('target') else None)
        z = payload.get('zMove') or {}
        if isinstance(z, dict):
            z_effect = term(terms, 'zMoveEffects', z['effect'], detail=True) if z.get('effect') else ''
            add('Z-Move effect', '; '.join(filter(None, (z_effect, boosts_text(z.get('boost', {}))))))
        effects = payload.get('secondaries') or ([payload['secondary']] if payload.get('secondary') else [])
        for effect in effects if isinstance(effects, list) else []:
            add('Secondary effect', effect_text(effect, terms))
        hit_effect = {key: payload[key] for key in ('boosts', 'status', 'volatileStatus', 'weather', 'terrain',
                     'sideCondition', 'slotCondition', 'pseudoWeather') if key in payload}
        if hit_effect:
            add('Effect', effect_text(hit_effect, terms, 'User' if payload.get('target') == 'self' else 'Target'))
        for key in ('self', 'selfBoost'):
            if payload.get(key):
                add('User effect', effect_text(payload[key], terms, 'User'))
        for key, label, suffix in [('drain', 'Drain', ' of damage dealt'), ('recoil', 'Recoil', ' of damage dealt'), ('heal', 'Healing', ' of maximum HP')]:
            if payload.get(key):
                add(label, fraction(payload[key])+suffix)
        for key, label in [('critRatio', 'Critical-hit ratio'), ('multihit', 'Number of hits'),
                           ('damage', 'Fixed damage'), ('ohko', 'One-hit knockout'),
                           ('forceSwitch', 'Forces target to switch'), ('selfSwitch', 'User switches out'),
                           ('selfdestruct', 'User faints'), ('breaksProtect', 'Breaks protection'),
                           ('ignoreAbility', 'Ignores target ability'), ('willCrit', 'Always critically hits'),
                           ('ignoreDefensive', 'Ignores Defense stat changes'), ('ignoreEvasion', 'Ignores evasion changes')]:
            if key in payload:
                add(label, payload[key])
    if section == 'held_items':
        for key, label in [('fling', 'Fling'), ('naturalGift', 'Natural Gift'), ('megaEvolves', 'Mega Evolution user'),
                           ('megaStone', 'Mega Evolution'), ('zMove', 'Z-Move'), ('zMoveType', 'Z-Move type'),
                           ('zMoveFrom', 'Required move'), ('itemUser', 'Usable by')]:
            if key in payload:
                add(label, payload[key])
    custom = payload.get('customFields', {})
    for key, value in custom.items() if isinstance(custom, dict) else []:
        meta = terms.get('customFields', {}).get(key, {})
        label = meta.get('name', friendly(key)) if isinstance(meta, dict) else str(meta)
        if isinstance(value, dict) and 'value' in value:
            label = value.get('name', label)
            text = display_value(value['value'])
            if value.get('description'):
                text += '. ' + str(value['description'])
        else:
            text = display_value(value)
        add(label, text)
    return fields


@lru_cache(maxsize=16)
def script_payloads(sources):
    # Reuse the existing custom-move reader; battle event functions are never called.
    return generator._parse_custom_moves_batch(tuple(text for _, text in sources))


def definition_section(path):
    # Action-effect animation timelines also live in .../action_effects/moves/;
    # they must never replace actual move definitions.
    match = re.match(r'^data/[^/]+/(?:(?:[^/]+/)?showdown/)?(moves|abilities|held_items)/', path)
    return match[1] if match else None


def load_layer(layer):
    records = {section: {} for section in SECTIONS}
    translations, terms, documents, warnings = {}, {}, [], []
    scripts = []
    for path, content in sorted(layer.resources.items()):
        if path.startswith('assets/') and path.endswith('/lang/en_us.json'):
            parsed = generator._read_lang_json_text(content.decode('utf-8-sig'), layer.fingerprint+path)
            translations.update(parsed or {})
        if not path.startswith('data/'):
            continue
        if '/dex_dictionary/' in path and path.endswith('.json'):
            try:
                doc = json.loads(content)
                if not isinstance(doc, dict) or doc.get('version', 1) != 1:
                    raise ValueError('expected a version 1 object')
                if any(not isinstance(doc.get(section, {}), dict) for section in (*SECTIONS, 'terms')):
                    raise ValueError('sections and terms must be JSON objects')
                if any(not isinstance(group, dict) for group in doc.get('terms', {}).values()):
                    raise ValueError('each terms group must be a JSON object')
                documents.append(doc)
            except (ValueError, UnicodeError) as error:
                warnings.append(f'{layer.name}: cannot read {path}: {error}')
            continue
        section = definition_section(path)
        if not section or not path.endswith(('.js', '.json')):
            continue
        if path.endswith('.js'):
            scripts.append((path, content.decode('utf-8-sig')))
        else:
            try:
                payload = json.loads(content)
                if not isinstance(payload, dict):
                    continue
                if section in payload and isinstance(payload[section], dict):
                    records[section].update({ident(k): v for k, v in payload[section].items() if isinstance(v, dict)})
                else:
                    records[section][ident(PurePosixPath(path).stem)] = {**payload, '_replace': not payload.get('inherit', False)}
            except (ValueError, UnicodeError) as error:
                warnings.append(f'{layer.name}: cannot read {path}: {error}')
    payloads = script_payloads(tuple(scripts)) if scripts else []
    if len(payloads) != len(scripts):
        warnings.append(f'{layer.name}: custom battle scripts could not be indexed; check that Node.js is installed.')
    for (path, _), payload in zip(scripts, payloads):
        section = definition_section(path)
        if isinstance(payload, dict) and payload:
            records[section][ident(PurePosixPath(path).stem)] = {**payload, '_replace': not payload.get('inherit', False)}
    for document in documents:
        for section in SECTIONS:
            for key, value in document.get(section, {}).items():
                if isinstance(value, dict):
                    token = ident(value.get('showdownId', key))
                    if section == 'held_items' and ':' in key:
                        value = {'item': key, **value}
                    previous = records[section].get(token)
                    entry = overlay(previous or {}, value)
                    if document.get('patchExisting') is True:
                        if previous is None:
                            entry['_patch_existing'] = True
                    else:
                        entry.pop('_patch_existing', None)
                    records[section][token] = entry
        terms = merge(terms, document.get('terms', {}))
    return records, translations, terms, warnings


def canonical(root):
    result = {section: {} for section in SECTIONS}
    texts = {}
    for section, export in EXPORTS.items():
        filename = 'items' if section == 'held_items' else section
        raw = generator._load_showdown_export(root/'showdown/data'/f'{filename}.js', export)
        text = generator._load_showdown_export(root/'showdown/data/text'/f'{filename}.js', export+'Text')
        texts[section] = text
        for key, value in raw.items():
            if isinstance(value, dict):
                result[section][ident(key)] = value
        overrides = generator._load_showdown_export(root/'showdown/data/mods/cobblemon'/f'{filename}.js', export)
        for key, value in overrides.items():
            if isinstance(value, dict):
                token = ident(key)
                result[section][token] = overlay(result[section].get(token, {}), value) if value.get('inherit') else value
    return result, texts


def item_candidates(resources, translations):
    result = {}
    for key in translations:
        match = re.fullmatch(r'item\.([a-z0-9_-]+)\.([a-z0-9_/-]+)', key)
        if match:
            result[f'{match[1]}:{match[2]}'] = key
    for path in resources:
        match = re.fullmatch(r'assets/([^/]+)/(?:models/item|items|textures/item)/(.+)\.(?:json|png)', path)
        if match:
            result.setdefault(f'{match[1]}:{match[2]}', '')
    return result


def build_dictionary(layers, root, vanilla, key):
    raw, texts = canonical(root)
    origins = {section: {} for section in SECTIONS}
    translations, terms, resources, owners, warnings = {}, {}, {}, {}, []
    translation_owners = {}
    for layer in layers:
        records, language, term_patch, notices = load_layer(layer)
        warnings.extend(notices)
        terms = merge(terms, term_patch)
        for section in SECTIONS:
            for token, payload in records[section].items():
                if payload.get('_patch_existing') and token not in raw[section]:
                    continue
                raw[section][token] = overlay({} if payload.get('_replace') else raw[section].get(token, {}), payload)
                if layer.id != 'base':
                    origins[section].setdefault(token, []).append(layer.name)
        for translation_key, value in language.items():
            if layer.id != 'base' and translations.get(translation_key) != value:
                match = re.match(r'(?:cobblemon\.)?(move|ability)\.([^.]+)(?:\.|$)', translation_key)
                if match:
                    section = 'moves' if match[1] == 'move' else 'abilities'
                    origins[section].setdefault(ident(match[2]), []).append(layer.name)
                item_match = re.match(r'item\.[^.]+\.([^.]+)', translation_key)
                if item_match:
                    origins['held_items'].setdefault(ident(item_match[1]), []).append(layer.name)
            translations[translation_key] = value
            if layer.id != 'base':
                translation_owners[translation_key] = layer.name
        for path, content in layer.resources.items():
            resources[path] = content
            if layer.id != 'base':
                owners[path] = layer.name
    # Configured TMs, rather than an inferred learnset or a Showdown number.
    tms = set()
    for path, content in resources.items():
        if re.match(r'^data/[^/]+/tms/', path) and path.endswith('.json'):
            try:
                payload = json.loads(content)
                if payload.get('enabled', True) is not False:
                    token = ident(payload.get('moveName', payload.get('move', '')))
                    if token:
                        tms.add(token)
                        if path in owners:
                            origins['moves'].setdefault(token, []).append(owners[path])
            except (ValueError, AttributeError):
                warnings.append(f'Cannot read TM definition: {path}')
    candidates = item_candidates(resources, translations)
    definitions = item_definitions((layer.resources for layer in layers), warnings)
    for item in definitions:
        candidates.setdefault(item, '')
    item_lookup = {}
    for item in sorted(candidates, key=lambda i: (not i.startswith('cobblemon:'), i)):
        item_lookup.setdefault(ident(item), item)
    # Cobblemon-specific held effects such as experience sharing are tag-defined.
    held_tag = set()
    for layer in layers:
        for path, content in layer.resources.items():
            if path.endswith('/tags/item/held/is_held_item.json'):
                try:
                    tag = json.loads(content)
                    if tag.get('replace'):
                        held_tag.clear()
                    for item in tag.get('values', []):
                        item = item.get('id', '') if isinstance(item, dict) else item
                        if isinstance(item, str) and not item.startswith('#'):
                            held_tag.add(item)
                            if layer.id != 'base':
                                origins['held_items'].setdefault(ident(item), []).append(layer.name)
                except (ValueError, AttributeError):
                    pass
    for item in held_tag:
        token = ident(item)
        raw['held_items'].setdefault(token, {'item': item})
    output = {section: [] for section in SECTIONS}
    icons = {}
    species_index = species_references(layers)
    for section in SECTIONS:
        for token, payload in raw[section].items():
            if payload.get('exists') is False or payload.get('functional') is False or payload.get('isPokeball'):
                continue
            item = payload.get('item', payload.get('item_id', item_lookup.get(token, ''))) if section == 'held_items' else ''
            if section == 'held_items' and (not re.fullmatch(r'[a-z0-9_.-]+:[a-z0-9_./-]+', str(item)) or '..' in item):
                continue
            fallback_name = payload.get('name') or friendly(token)
            text = texts.get(section, {}).get(token, {})
            description = payload.get('description') or payload.get('desc') or payload.get('shortDesc') or text.get('desc') or text.get('shortDesc', '')
            if section == 'moves':
                name_keys = [f'cobblemon.move.{token}']
                desc_keys = [f'cobblemon.move.{token}.desc', f'move.{token}.desc', f'move.{token}.shortDesc']
            elif section == 'abilities':
                name_keys = [f'cobblemon.ability.{token}']
                desc_keys = [f'cobblemon.ability.{token}.desc', f'ability.{token}.desc', f'ability.{token}.shortDesc']
            else:
                name_keys = [f'item.{item.replace(":", ".")}']
                desc_keys = [name_keys[0]+suffix for suffix in ('.desc', '.description', '.tooltip')]
            name = next((translations[k] for k in name_keys if translations.get(k)), fallback_name)
            description = next((translations[k] for k in desc_keys if translations.get(k)), description)
            changed = set(origins[section].get(token, []))
            if item:
                if not str(description or '').strip():
                    used_keys = set()
                    description = lore_description(payload, translations, used_keys=used_keys)
                    definition, source = definitions.get(item, ({}, ''))
                    if not description:
                        description = lore_description(definition, translations, used_keys=used_keys)
                        if description and source in owners:
                            changed.add(owners[source])
                    if description:
                        changed.update(translation_owners[key] for key in used_keys if key in translation_owners)
                namespace, path = item.split(':', 1)
                for asset in (f'assets/{namespace}/textures/item/{path}.png', f'assets/{namespace}/models/item/{path}.json', f'assets/{namespace}/items/{path}.json'):
                    if asset in owners:
                        changed.add(owners[asset])
            flags = payload.get('flags', {})
            row = {'id': token, 'name': str(name), 'description': str(description or ''),
                   'modified': bool(changed), 'addons': sorted(changed), 'fields': details(payload, section, terms),
                   'flags': [{'id': flag, 'name': term(terms, 'flags', flag), 'description': term(terms, 'flags', flag, detail=True)}
                             for flag, enabled in flags.items() if enabled] if isinstance(flags, dict) else [],
                   'icon_url': ''}
            if item:
                references = item_reference_parts(payload, species_index)
                for field in row['fields']:
                    if field['label'] in references:
                        field['parts'] = references[field['label']]
            if section == 'moves':
                z_power, max_power = move_powers(payload, token)
                row.update(type=payload.get('type', 'Unknown'), category=payload.get('category', 'Unknown'),
                           power=payload.get('basePower', payload.get('power', '-')), pp=payload.get('pp', '-'),
                           accuracy='Always hits' if payload.get('accuracy') is True else payload.get('accuracy', '-'),
                           priority=payload.get('priority', 0), tm=token in tms,
                           z_power=z_power, max_power=max_power)
            if item:
                spec = {'item_id': item, **{k: payload[k] for k in ('item_model', 'custom_model_data') if k in payload}}
                icon_id = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:24]
                icons[icon_id] = spec
                row.update(item_id=item, icon_url=f'/dictionary-icons/{key}/{icon_id}.png')
            row['search'] = ' '.join([row['id'], row['name'], row['description'], item,
                str(row.get('type', '')), str(row.get('category', ''))] +
                [f['value'] for f in row['fields']] +
                [value for flag in row['flags'] for value in (flag['id'], flag['name'])]).casefold()
            output[section].append(row)
        output[section].sort(key=lambda row: (row['name'].casefold(), row['id']))
    recipes = build_recipes(layers, translations, icons, key, warnings,
        minecraft_version=vanilla.version, known_items=set(candidates) | {'minecraft:'+item for item in vanilla.items})
    for item, row in recipes['recipe_items'].items():
        definition, source = definitions.get(item, ({}, ''))
        namespace, path = item.split(':', 1)
        files = [source, f'assets/{namespace}/items/{path}.json',
                 f'assets/{namespace}/models/item/{path}.json', f'assets/{namespace}/textures/item/{path}.png']
        changed = {owners[path] for path in files if path in owners}
        changed.update(translation_owners[key] for key in (
            'item.'+item.replace(':', '.'), 'block.'+item.replace(':', '.')) if key in translation_owners)
        row.update(modified=bool(changed), addons=sorted(changed))
        if not row['description']:
            row['description'] = lore_description(definition, translations)
        for suffix in ('.desc', '.description', '.tooltip'):
            translated = translations.get('item.'+item.replace(':', '.')+suffix)
            if translated:
                row['description'] = str(translated)
                break
    return {'key': key, 'sections': output, 'item_icons': icons, 'warnings': warnings, **recipes}
