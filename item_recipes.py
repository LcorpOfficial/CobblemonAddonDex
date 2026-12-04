"""Selection-aware recipe diagrams compiled alongside the dictionary."""
import hashlib
import json
from functools import lru_cache
from pathlib import Path
import re

from item_lore import text_content


_RESOURCE = re.compile(r'data/([^/]+)/recipes?/(.+)\.json$')
_TAG = re.compile(r'data/([^/]+)/tags/items?/(.+)\.json$')
_ID = re.compile(r'[a-z0-9_.-]+:[a-z0-9_./-]+')
_TAG_DATA = Path(__file__).parent/'static/data/item-tags'
_TYPES = {
    'minecraft:crafting_shaped': ('Crafting', 'crafting'),
    'minecraft:crafting_shapeless': ('Shapeless crafting', 'crafting'),
    'minecraft:smelting': ('Smelting', 'furnace'),
    'minecraft:blasting': ('Blasting', 'furnace'),
    'minecraft:smoking': ('Smoking', 'furnace'),
    'minecraft:campfire_cooking': ('Campfire cooking', 'furnace'),
    'minecraft:stonecutting': ('Stonecutting', 'stonecutting'),
    'minecraft:smithing': ('Smithing', 'smithing'),
    'minecraft:smithing_transform': ('Smithing', 'smithing'),
    'minecraft:smithing_trim': ('Armor trimming', 'smithing'),
    'cobblemon:brewing_stand': ('Brewing', 'brewing'),
    'minecraft:brewing': ('Brewing', 'brewing'),
    'cobblemon:cooking_pot': ('Campfire pot', 'pot'),
    'cobblemon:cooking_pot_shapeless': ('Campfire pot (shapeless)', 'pot'),
}


def _title(value):
    return str(value).split(':')[-1].replace('_', ' ').replace('/', ' / ').title()


def _item_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) and '..' not in value


def tag_baseline_signature(version):
    path = _TAG_DATA/f'{version}.json'
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else f'no-tags:{version}'


@lru_cache(maxsize=4)
def _baseline(version):
    path = _TAG_DATA/f'{version}.json'
    if not path.is_file():
        return {}
    return json.loads(path.read_bytes())['tags']


def _tags(layers, version='1.21.1', known_items=None):
    tags = {key: list(value['values']) for key, value in _baseline(version).items()}
    for layer in layers:
        for path, content in sorted(layer.resources.items()):
            match = _TAG.fullmatch(path)
            if not match:
                continue
            try:
                payload = json.loads(content)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(payload, dict) or not isinstance(payload.get('values', []), list):
                continue
            key = f'{match[1]}:{match[2]}'
            tags[key] = ([] if payload.get('replace') else tags.get(key, [])) + payload.get('values', [])
    def resolve(key, seen):
        if key in seen:
            return []
        result = []
        for value in tags.get(key, []):
            optional = isinstance(value, dict) and value.get('required') is False
            value = value.get('id') if isinstance(value, dict) else value
            if not isinstance(value, str):
                continue
            if optional and not value.startswith('#') and known_items is not None and value not in known_items:
                continue
            values = resolve(value[1:], seen | {key}) if value.startswith('#') else [value]
            result.extend(item for item in values if _item_id(item) and item not in result)
        return result
    return {key: resolve(key, set()) for key in tags}


class RecipeItems:
    def __init__(self, translations, icons, key, tags):
        self.translations, self.icons, self.key, self.tags = translations, icons, key, tags
        self.items = {}

    def item(self, item, components=None):
        components = components if isinstance(components, dict) else {}
        name = next((self.translations[k] for k in (
            'item.'+item.replace(':', '.'), 'block.'+item.replace(':', '.'))
            if self.translations.get(k)), _title(item))
        base_name = str(name)
        custom_name = components.get('minecraft:item_name', components.get('minecraft:custom_name'))
        if custom_name:
            name = text_content(custom_name, self.translations) or name
        potion = components.get('minecraft:potion_contents')
        if not custom_name and isinstance(potion, dict) and isinstance(potion.get('potion'), str):
            name = f'{name} ({_title(potion["potion"])})'
        spec = {'item_id': item}
        for component, key in [('minecraft:custom_model_data', 'custom_model_data'),
                               ('minecraft:item_model', 'item_model')]:
            if component in components:
                spec[key] = components[component]
        icon_id = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:24]
        self.icons[icon_id] = spec
        option = {'id': item, 'name': str(name),
                  'icon_url': f'/dictionary-icons/{self.key}/{icon_id}.png'}
        if item not in self.items:
            base_spec = {'item_id': item}
            base_icon = hashlib.sha256(json.dumps(base_spec, sort_keys=True).encode()).hexdigest()[:24]
            self.icons[base_icon] = base_spec
            self.items[item] = {'id': item, 'item_id': item, 'name': base_name, 'description': '',
                'icon_url': f'/dictionary-icons/{self.key}/{base_icon}.png',
                'fields': [], 'flags': [], 'modified': False, 'addons': []}
        return option

    def slot(self, value, *, role='', depth=0):
        if depth > 12 or value is None:
            return None
        count, chance, label, notes, tags = 1, None, '', [], []
        if isinstance(value, str):
            value = {'tag': value[1:]} if value.startswith('#') else {'item': value}
        if isinstance(value, list):
            options = []
            for choice in value:
                slot = self.slot(choice, depth=depth+1)
                if slot:
                    options.extend({**option, 'count': slot['count']} for option in slot['options'])
                    tags.extend(slot['tags'])
                    if slot['label']:
                        notes.append(slot['label'])
            if not options and not notes:
                return None
            label = ' or '.join(dict.fromkeys(notes))
        elif isinstance(value, dict):
            if isinstance(value.get('item'), dict):
                return self.slot({**value['item'], **{k: v for k, v in value.items() if k != 'item'}},
                                 role=role, depth=depth+1)
            if 'result' in value and not any(k in value for k in ('item', 'id', 'tag', 'fluid')):
                nested = value['result']
                if isinstance(nested, str):
                    nested = {'id': nested}
                if isinstance(nested, dict):
                    return self.slot({**nested, **{k: v for k, v in value.items() if k != 'result'}},
                                     role=role, depth=depth+1)
            count = value.get('count', 1)
            chance = value.get('chance')
            if 'fluid' in value or value.get('type') in {'neoforge:tag', 'fabric:fluid'}:
                fluid = value.get('fluid', '#'+str(value.get('tag', '')))
                label = _title(fluid) + ' (fluid)'
                notes.append(f'{value["amount"]} units' if 'amount' in value else '')
                options = []
                if isinstance(value.get('tag'), str):
                    tags.append(value['tag'].removeprefix('#'))
            elif isinstance(value.get('tag'), str):
                tag = value['tag'].removeprefix('#')
                tags.append(tag)
                label = 'Any '+_title(tag)
                notes.append('#'+tag)
                members = self.tags.get(tag, [])
                options = [self.item(item) for item in members]
            else:
                item = value.get('item', value.get('id'))
                if not _item_id(item):
                    # Custom ingredient wrappers commonly keep the item under
                    # ingredient/value rather than use vanilla's item key.
                    for key in ('ingredient', 'value', 'items'):
                        if key in value:
                            return self.slot(value[key], role=role, depth=depth+1)
                    return None
                options = [self.item(item, value.get('components'))]
        else:
            return None
        return {'options': options, 'count': count, 'chance': chance, 'label': label,
                'note': '; '.join(filter(None, notes)), 'role': role, 'tags': list(dict.fromkeys(tags))}


def _values(value):
    return value if isinstance(value, list) else [value]


def _conditions(payload):
    mods = []
    def visit(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {'modid', 'mod_id'} and isinstance(child, str):
                    mods.append(child)
                elif key == 'values' and isinstance(child, list):
                    mods.extend(item for item in child if isinstance(item, str))
                else:
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    conditions = [payload[key] for key in ('fabric:load_conditions', 'neoforge:conditions', 'conditions')
                  if key in payload]
    visit(conditions)
    return ('Conditional recipe · '+', '.join(dict.fromkeys(mods))) if mods else (
        'Conditional recipe' if conditions else '')


def build_recipes(layers, translations, icons, key, warnings, *, minecraft_version='1.21.1', known_items=None):
    registry = RecipeItems(translations, icons, key, _tags(layers, minecraft_version, known_items))
    resources = {path: (content, layer, priority) for priority, layer in enumerate(layers) for path, content in layer.resources.items()
                 if _RESOURCE.fullmatch(path)}
    recipes, by_output = {}, {}
    for path, (content, layer, _priority) in sorted(resources.items(), key=lambda entry: (entry[1][2], entry[0])):
        match = _RESOURCE.fullmatch(path)
        recipe_id = f'{match[1]}:{match[2]}'
        recipes.pop(recipe_id, None)
        try:
            raw = json.loads(content)
            if not isinstance(raw, dict):
                raise ValueError('expected an object')
            if raw.get('enabled') is False:
                continue
            recipe = _recipe(raw, recipe_id, registry)
            if not recipe or not recipe['outputs']:
                continue
            recipe.update(source='Base Cobblemon' if getattr(layer, 'id', '') == 'base' else layer.name,
                          conditional=_conditions(raw))
            recipes[recipe_id] = recipe
        except (ValueError, TypeError, AttributeError, KeyError, IndexError):
            warnings.append(f'Cannot read recipe: {path}')
    for recipe_id, recipe in recipes.items():
        for item in dict.fromkeys(option['id'] for slot in recipe['outputs'] for option in slot['options']):
            by_output.setdefault(item, []).append(recipe_id)
    return {'recipes': recipes, 'recipes_by_output': by_output, 'recipe_items': registry.items}


def _recipe(raw, recipe_id, registry):
    recipe_type = str(raw.get('type', ''))
    if not recipe_type:
        return None
    if ':' not in recipe_type:
        recipe_type = 'minecraft:'+recipe_type
    label, layout = _TYPES.get(recipe_type, (_title(recipe_type), 'flow'))
    result = raw.get('result', raw.get('results', raw.get('output', raw.get('outputs'))))
    if isinstance(result, str) and 'count' in raw:
        result = {'id': result, 'count': raw['count']}
    outputs = [slot for value in _values(result) if (slot := registry.slot(value))]
    # Crops and other serializers can nest their result stacks under drops.
    if not outputs and isinstance(raw.get('drops'), list):
        for drop in raw['drops']:
            if isinstance(drop, dict):
                outputs.extend(slot for value in _values(drop.get('items', drop.get('result')))
                               if (slot := registry.slot(value)))
    inputs, grid, seasonings = [], [], []
    if layout in {'crafting', 'pot'}:
        pattern, keys = raw.get('pattern'), raw.get('key', {})
        if isinstance(pattern, list) and pattern and isinstance(keys, dict):
            if len(pattern) <= 3 and all(isinstance(row, str) and len(row) <= 3 for row in pattern):
                for row in pattern:
                    grid.extend(registry.slot(keys.get(character)) if character != ' ' else None for character in row.ljust(3))
                grid.extend([None]*(9-len(grid)))
            else:
                layout = 'flow'
                inputs = [slot for value in keys.values() if (slot := registry.slot(value))]
        else:
            inputs = [slot for value in _values(raw.get('ingredients', [])) if (slot := registry.slot(value))]
            if len(inputs) <= 9:
                grid = inputs + [None]*(9-len(inputs))
            else:
                layout = 'flow'
        if layout == 'pot':
            tag = raw.get('seasoningTag')
            seasoning = registry.slot({'tag': tag}, role='Optional seasoning') if tag and tag != 'cobblemon:empty' else None
            seasonings = [seasoning, None, None]
    elif layout == 'smithing':
        inputs = [registry.slot(raw.get(field), role=field.title()) for field in ('template', 'base', 'addition')]
    elif layout == 'brewing':
        inputs = [registry.slot(raw.get('input', raw.get('ingredient')), role='Reagent'),
                  registry.slot(raw.get('bottle', raw.get('base')), role='Bottle')]
    elif layout in {'stonecutting', 'furnace'}:
        inputs = [registry.slot(raw.get('ingredient', raw.get('input')))]
    else:
        for field in ('ingredients', 'ingredient', 'input', 'inputs', 'base', 'addition',
                      'template', 'bottle', 'container', 'tool', 'soil', 'fluid'):
            if field in raw:
                for value in _values(raw[field]):
                    slot = registry.slot({'fluid': value} if field == 'fluid' and isinstance(value, str) else value,
                                         role=field.title() if field in {'tool', 'container', 'soil'} else '')
                    if slot:
                        inputs.append(slot)
    notes = []
    for field in ('cookingtime', 'cooking_time', 'processingTime', 'processing_time', 'grow_time'):
        if isinstance(raw.get(field), (int, float)):
            notes.append(f'{raw[field]/20:g} seconds')
    if isinstance(raw.get('experience'), (int, float)):
        notes.append(f'{raw["experience"]:g} XP')
    if raw.get('heatRequirement'):
        notes.append(_title(raw['heatRequirement']))
    if isinstance(raw.get('tool'), dict) and raw['tool'].get('action'):
        notes.append('Required tool action: '+_title(raw['tool']['action']))
    stages = []
    for step in raw.get('sequence', []) if isinstance(raw.get('sequence'), list) else []:
        if isinstance(step, dict) and isinstance(step.get('type'), str):
            stages.append(_title(step['type']))
    if raw.get('loops'):
        notes.append(f'{raw["loops"]} loops')
    if recipe_type not in _TYPES:
        notes.append(recipe_type)
    return {'id': recipe_id, 'type': recipe_type, 'label': label, 'layout': layout,
            'grid': grid, 'inputs': inputs, 'outputs': outputs, 'seasonings': seasonings,
            'notes': notes, 'stages': stages}
