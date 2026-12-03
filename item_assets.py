"""Local PrismarineJS vanilla assets beneath the selected pack resources."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

import generate_website_dex_csv as generator

REPOSITORY = 'https://github.com/PrismarineJS/minecraft-assets.git'
DEFAULT_VERSION = '1.21.1'


def minecraft_version(project):
    properties = project / 'source/cobblemon/gradle.properties'
    if properties.exists():
        match = re.search(r'^\s*mc_version\s*=\s*([\d.]+)\s*$', properties.read_text(encoding='utf-8'), re.M)
        if match:
            return match[1]
    return DEFAULT_VERSION


def sync_vanilla_assets(project):
    checkout = project / 'source/minecraft-assets'
    checkout.parent.mkdir(parents=True, exist_ok=True)
    if not (checkout / '.git').exists():
        subprocess.run(['git','clone','--depth','1','--filter=blob:none','--sparse',REPOSITORY,str(checkout)], check=True)
    else:
        subprocess.run(['git','-C',str(checkout),'pull','--ff-only'],check=True)
    subprocess.run(['git','-C',str(checkout),'sparse-checkout','set',f'data/{minecraft_version(project)}'],check=True)


class VanillaAssets:
    def __init__(self, project):
        self.version = minecraft_version(project)
        self.root = project / 'source/minecraft-assets/data' / self.version
        self.items = {}
        self.models = {}
        self.available = (self.root / 'items_textures.json').is_file()
        if self.available:
            self.items = {item['name']:item for item in json.loads((self.root / 'items_textures.json').read_bytes())}
            models = self.root / 'blocks_models.json'
            if models.exists():
                self.models = json.loads(models.read_bytes())
        digest = hashlib.sha256(self.version.encode())
        if self.root.is_dir():
            for path in sorted(self.root.rglob('*')):
                if path.is_file():
                    stat = path.stat()
                    digest.update(f'{path.relative_to(self.root).as_posix()}:{stat.st_mtime_ns}:{stat.st_size}'.encode())
        self.signature = digest.hexdigest()

    def texture(self, asset_key):
        prefix = 'assets/minecraft/textures/'
        if not asset_key.startswith(prefix):
            return None
        relative = asset_key[len(prefix):]
        first, separator, rest = relative.partition('/')
        first = {'item':'items','block':'blocks'}.get(first,first)
        path = self.root / first / rest if separator else self.root / relative
        if not path.resolve().is_relative_to(self.root.resolve()):
            return None
        return path.read_bytes() if path.is_file() else None

    def model(self, asset_key):
        block = 'assets/minecraft/models/block/'
        item = 'assets/minecraft/models/item/'
        if asset_key.startswith(block) and asset_key.endswith('.json'):
            return self.models.get(asset_key[len(block):-5])
        if asset_key.startswith(item) and asset_key.endswith('.json'):
            record = self.items.get(asset_key[len(item):-5])
            if not record:
                return None
            model = str(record.get('model','')).split(':')[-1].removeprefix('block/')
            if model in self.models:
                return {'parent':f'minecraft:block/{model}'}
            texture = record.get('texture')
            if texture:
                return {'parent':'minecraft:item/generated','textures':{'layer0':texture}}
        return None


class ItemAssets:
    """The inherited item renderer's interface with pack-first resource lookup."""
    def __init__(self, resources, vanilla):
        self.resources = resources
        self.vanilla = vanilla
        self.parsed = {}

    def read_bytes(self, key):
        normalized = key.replace('\\','/').lstrip('/').lower()
        content = self.resources.get(normalized)
        return content if content is not None else self.vanilla.texture(normalized)

    def read_json(self, key):
        if key not in self.parsed:
            content = self.resources.get(key)
            try:
                self.parsed[key] = json.loads(content) if content is not None else self.vanilla.model(key)
            except (ValueError, UnicodeError):
                self.parsed[key] = None
        return self.parsed[key]

    def has_item(self, item_id):
        namespace, path = item_id.split(':',1)
        return bool(self.read_json(f'assets/{namespace}/items/{path}.json') or
                    self.read_json(f'assets/{namespace}/models/item/{path}.json') or
                    self.read_bytes(f'assets/{namespace}/textures/item/{path}.png') or
                    self.read_bytes(f'assets/{namespace}/textures/block/{path}.png') or
                    self.vanilla.items.get(path,{}).get('texture'))


def enrich_item_icons(rows, resources, vanilla, dataset_key):
    assets = ItemAssets(resources,vanilla)
    specs, available = {}, {}
    def visit(value):
        if isinstance(value,dict):
            item_id = str(value.get('item_id','')).lower()
            if re.fullmatch(r'[a-z0-9_.-]+:[a-z0-9_./-]+',item_id) and '..' not in item_id:
                if item_id not in available:
                    available[item_id] = assets.has_item(item_id)
                if available[item_id] or value.get('item_model'):
                    spec = {'item_id':item_id}
                    spec.update({key:value[key] for key in ('custom_model_data','item_model') if key in value})
                    icon_id = hashlib.sha256(json.dumps(spec,sort_keys=True).encode()).hexdigest()[:24]
                    specs[icon_id] = spec
                    value['icon_url'] = f'/item-icons/{dataset_key}/{icon_id}.png'
            for child in value.values():
                if isinstance(child,(dict,list)):
                    visit(child)
        elif isinstance(value,list):
            for child in value:
                visit(child)
    for row in rows:
        for field in ('drops_json','item_cosmetics_json','interactions_json','evolutions_json'):
            values = json.loads(row.get(field,'[]') or '[]')
            visit(values)
            row[field] = json.dumps(values,ensure_ascii=False,separators=(',',':'))
    return specs


def render_item(resources, vanilla, spec, output):
    assets = ItemAssets(resources,vanilla)
    return generator._write_item_icon(assets,spec['item_id'],output,
                                      spec.get('custom_model_data'),spec.get('item_model',''))
