from __future__ import annotations

import csv
import functools
import hashlib
import json
import re
import ast
import random
import shlex
import threading
import io
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from collections import defaultdict
from difflib import SequenceMatcher
from decimal import Decimal, InvalidOperation
from itertools import product
from pathlib import Path
from typing import Any, Dict, List, Tuple
from urllib.parse import quote

from flask import Flask, Response, abort, g, has_request_context, jsonify, redirect, render_template, request, url_for, send_file

from evolution_requirements import with_blood_stone_event_requirement
import sightings
from resource_names import strip_resource_namespace
from addon_data import AddonCatalog, sync_source
from pack_media import ModelReference, render_model
from model_cache import prepare_model, reuse_model
from item_assets import render_item
from item_cache import missing_icon, write_icon
from view_cache import load_views, save_views
from runtime_config import SELECTION_CACHE_LIMIT, configure_proxy
from site_config import load_site_config
from dictionary_query import compile_query

app = Flask(__name__)
configure_proxy(app)

BASE_DIR = Path(__file__).parent
APP_PORT = 5001
CSV_PATH = BASE_DIR / "data" / "species_forms.csv"
INDEX_PATH = BASE_DIR / "data" / "move_ability_index.json"
STATIC_IMAGES_DIR = BASE_DIR / "static" / "images"
STATIC_MODELS_DIR = BASE_DIR / "static" / "models"
MEDIA_CACHE_PATH = BASE_DIR / "data" / "media_resolution_cache.json"
MEDIA_CACHE_VERSION = 2
POKEMON_IMAGE_EXCLUDED_DIRS = {"items"}
CUSTOM_DIR = BASE_DIR / "custom"
SITE_CONFIG = load_site_config(CUSTOM_DIR)
ADDON_COOKIE = "cobblemon_addon_dex_selection"
_CATALOG = None
_CATALOG_LOCK = threading.RLock()
_NORMALIZE_LOCK = threading.Lock()
_DATASET_ENTRIES = OrderedDict()
_BROWSE_CHOICES = OrderedDict()
_PACK_MEDIA_LOCK = threading.Lock()
_ITEM_ICON_LOCK = threading.Lock()


def addon_catalog():
    global _CATALOG
    with _CATALOG_LOCK:
        if _CATALOG is None:
            _CATALOG = AddonCatalog(BASE_DIR)
        return _CATALOG


def selected_addons():
    catalog = addon_catalog()
    if not SITE_CONFIG.allow_addon_selection:
        return catalog.selection()
    try:
        saved = json.loads(request.cookies.get(ADDON_COOKIE, "null"))
        if isinstance(saved, list):
            return catalog.selection(saved)
    except (ValueError, TypeError):
        pass
    return catalog.selection()


def current_dataset():
    if has_request_context():
        if "addon_dataset" not in g:
            g.addon_dataset = addon_catalog().dataset(selected_addons())
        return g.addon_dataset
    return addon_catalog().dataset()


@app.before_request
def bind_addon_dataset():
    # Static requests and the selection endpoint don't need a compiled dataset.
    if request.endpoint in {'home','browse','api_search'} and not selected_addons():
        return
    if request.endpoint in {"home", "browse", "dex_entry", "api_search", "pack_asset", "pack_model", "item_icon"}:
        g.sightings_token = sightings.INDEX_CONTEXT.set(current_dataset().sightings)


@app.teardown_request
def reset_addon_dataset(_error):
    token = g.pop("sightings_token", None)
    if token is not None:
        sightings.INDEX_CONTEXT.reset(token)


@app.route("/api/addons", methods=["GET", "PUT"])
def configure_addons():
    if request.method == "PUT" and not SITE_CONFIG.allow_addon_selection:
        response = jsonify(error="Addon selection is disabled by the site administrator.")
        response.headers["Cache-Control"] = "private, no-store"
        return response, 403
    catalog = addon_catalog()
    selected = selected_addons()
    if request.method == "PUT":
        payload = request.get_json(silent=True)
        enabled = payload.get("enabled") if isinstance(payload, dict) else None
        if not isinstance(enabled, list) or not all(isinstance(item, str) for item in enabled):
            return jsonify(error="enabled must be a list of addon IDs"), 400
        unknown = set(enabled) - {identifier for addon in catalog.addons for identifier in (addon.id, *addon.legacy_ids)}
        if unknown:
            return jsonify(error="Unknown addon IDs; reload the page and try again."), 400
        selected = catalog.selection(enabled)
    response = jsonify(enabled=list(selected), addons=[
        {"id": addon.id, "name": addon.name, "mod_ids": addon.mod_ids, "enabled": addon.id in selected,
         "icon_url": url_for("addon_icon", addon_id=addon.id), "warnings": addon.warnings}
        for addon in catalog.addons
    ], warnings=catalog.warnings, revision=catalog.revision,
       allow_addon_selection=SITE_CONFIG.allow_addon_selection)
    if request.method == "PUT":
        response.set_cookie(ADDON_COOKIE, json.dumps(list(selected)), max_age=31536000,
                            httponly=True, secure=request.is_secure, samesite="Lax", path="/")
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.get("/healthz")
def healthz():
    """Check the web process without loading a catalog or compiling a dataset."""
    response = jsonify(status="ok")
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get('/dictionary')
def dictionary():
    catalog = addon_catalog()
    selected = selected_addons()
    section = request.args.get('tab', 'held_items')
    if section not in {'held_items', 'abilities', 'moves'}:
        section = 'held_items'
    include_base = request.args.get('scope') == 'all'
    query = request.args.get('q', '').strip()[:200]
    matches = compile_query(query)
    # An empty addon-only view needs no Showdown extraction or data compilation.
    payload = catalog.dictionary(selected) if include_base or selected else {
        'sections': {key: [] for key in ('held_items', 'abilities', 'moves')}, 'warnings': []}
    sections = {key: [row for row in rows if (include_base or row['modified'])
                     and matches(row)]
                for key, rows in payload['sections'].items()}
    total = len(sections[section])
    pages = max(1, (total+49)//50)
    page = min(max(request.args.get('page', 1, type=int) or 1, 1), pages)
    entries = [_dictionary_card(section, row) for row in sections[section][(page-1)*50:page*50]]
    args = {'tab': section, 'scope': 'all' if include_base else 'addons', 'q': query}
    return render_template('dictionary.html', entries=entries, section=section,
        include_base=include_base, query=query, total=total, page=page, pages=pages,
        tabs=[{'id': key, 'name': name, 'count': len(sections[key]),
               'url': url_for('dictionary', **{**args, 'tab': key})}
              for key, name in [('held_items', 'Held items'), ('abilities', 'Abilities'), ('moves', 'Moves')]],
        prev_page_url=url_for('dictionary', **args, page=page-1) if page > 1 else '',
        next_page_url=url_for('dictionary', **args, page=page+1) if page < pages else '',
        dictionary_warnings=payload['warnings'])


def _dictionary_entry_url(section, value):
    if section == 'held_items':
        entry_id = _item_reference_key(value)
        if not entry_id:
            return ''
        if 'dictionary_held_items' not in g:
            payload = addon_catalog().dictionary(selected_addons())
            g.dictionary_held_items = {row['item_id'] for row in payload['sections']['held_items']}
            g.dictionary_held_items.update(payload['recipe_items'])
        if entry_id not in g.dictionary_held_items:
            return url_for('browse', item=entry_id, include_forms=1)
    elif section == 'moves':
        entry_id = _move_filter_key(value)
    else:
        entry_id = _norm_lookup_id(value)
    return url_for('dictionary_entry', section=section, entry_id=entry_id) if entry_id else ''


def _dictionary_card(section, row):
    entry = dict(row)
    if section == 'moves':
        entry['type_meta'] = _build_type_meta(str(entry.get('type') or 'Unknown'))
        usage = {'move': entry['id'], 'move_method': [key for key, _ in MOVE_LEARN_METHODS]}
    elif section == 'abilities':
        usage = {'ability': entry['id']}
    else:
        usage = {'drop': entry['item_id']}
    entry['url'] = url_for('dictionary_entry', section=section, entry_id=entry.get('item_id') or entry['id'])
    entry['usage_url'] = url_for('browse', include_forms=1, **usage)
    include_base = request.args.get('scope') == 'all' if request.endpoint == 'dictionary' else not row.get('modified', True)
    entry['flags'] = [{**flag, 'url': url_for('dictionary', tab=section,
        scope='all' if include_base else 'addons', q=f'flag:{shlex.quote(flag["id"])}')}
        for flag in row.get('flags', [])]
    return entry


@app.get('/dictionary/<section>/<path:entry_id>')
def dictionary_entry(section, entry_id):
    if section not in {'held_items', 'abilities', 'moves'}:
        abort(404)
    key = _drop_filter_key(entry_id) if section == 'held_items' else _norm_lookup_id(entry_id)
    if not key:
        abort(404)
    if section == 'held_items' and not re.fullmatch(r'[a-z0-9_.-]+:[a-z0-9_./-]+', entry_id):
        abort(404)
    payload = addon_catalog().dictionary(selected_addons())
    id_field = 'item_id' if section == 'held_items' else 'id'
    record = next((row for row in payload['sections'][section] if row[id_field] == key), None)
    if record is None and section == 'held_items':
        record = payload['recipe_items'].get(key)
    if record is None:
        if section == 'held_items':
            return redirect(url_for('browse', item=key, include_forms=1))
        record = _dictionary_species_reference(section, key)
    if record is None:
        abort(404)
    recipes = [payload['recipes'][recipe] for recipe in payload['recipes_by_output'].get(key, [])] if section == 'held_items' else []
    return render_template('dictionary_entry.html', entry=_dictionary_card(section, record),
                           section=section, recipes=recipes)


@app.get('/dictionary-icons/<dataset_key>/<icon_id>.png')
def dictionary_icon(dataset_key, icon_id):
    catalog = addon_catalog()
    payload = catalog.dictionary(selected_addons())
    spec = payload['item_icons'].get(icon_id) if payload['key'] == dataset_key else None
    if spec is None:
        abort(404)
    output = BASE_DIR / 'data/item-icons' / f'dictionary-{dataset_key}-{icon_id}.png'
    if output.is_file():
        return send_file(output, mimetype='image/png', max_age=0)
    if missing_icon(output).is_file():
        return send_file(STATIC_IMAGES_DIR / 'fallback.png', mimetype='image/png', max_age=0)
    with _ITEM_ICON_LOCK:
        if not output.is_file():
            if missing_icon(output).is_file() or not write_icon(
                    output, payload['resources'], catalog.vanilla, spec, renderer=render_item):
                return send_file(STATIC_IMAGES_DIR / 'fallback.png', mimetype='image/png', max_age=0)
    return send_file(output, mimetype='image/png', max_age=0)


@app.route("/addons/<addon_id>/pack.png")
def addon_icon(addon_id):
    addon = next((item for item in addon_catalog().addons if item.id == addon_id), None)
    if addon is None:
        abort(404)
    if addon.icon:
        return send_file(io.BytesIO(addon.icon), mimetype="image/png", max_age=0)
    return send_file(STATIC_IMAGES_DIR / "fallback.png", mimetype="image/png", max_age=0)


@app.route("/pack-assets/<path:resource>")
def pack_asset(resource):
    content = current_dataset().resources.get(resource)
    if content is None or not resource.startswith("assets/"):
        abort(404)
    return send_file(io.BytesIO(content), download_name=Path(resource).name, max_age=0)


@app.route("/pack-models/<dataset_key>/<model_id>.gltf")
def pack_model(dataset_key, model_id):
    dataset = current_dataset()
    if dataset_key != dataset.key:
        abort(404)
    if not re.fullmatch(r"[0-9a-f]{24}", model_id):
        abort(404)
    output = BASE_DIR / "data/models" / f"{dataset.key}-{model_id}.gltf"
    if output.exists():
        # The file is already tied to this selected dataset and content hash.
        # Avoid paging through every species row for each new browser's models.
        return _send_pack_model(output)
    match = next(((row, prefix) for row in dataset.rows for prefix in ("pack", "pack_shiny")
                  if row.get(f"{prefix}_model_id") == model_id), None)
    if match is None:
        abort(404)
    row, prefix = match
    spec = row.get(f"{prefix}_model_spec")
    if spec is None:
        spec = {'geometry': row['pack_geometry'], 'texture': row['pack_texture']}
    reference = ModelReference(**spec)
    if reuse_model(output, dataset.resources, reference):
        return _send_pack_model(output)
    if not output.exists():
        with _PACK_MEDIA_LOCK:
            if not output.exists():
                prepare_model(output, dataset.resources, reference, renderer=render_model)
    return _send_pack_model(output)


def _send_pack_model(output):
    compressed = output.with_suffix(output.suffix + '.gz')
    use_gzip = (request.accept_encodings['gzip'] > 0 and compressed.is_file()
                and compressed.stat().st_mtime_ns >= output.stat().st_mtime_ns)
    response = send_file(compressed if use_gzip else output,
                         download_name=output.name, mimetype='model/gltf+json', max_age=0)
    if use_gzip:
        response.headers['Content-Encoding'] = 'gzip'
    response.vary.add('Accept-Encoding')
    return response


@app.route('/item-icons/<dataset_key>/<icon_id>.png')
def item_icon(dataset_key,icon_id):
    dataset = current_dataset()
    spec = dataset.item_icons.get(icon_id) if dataset_key == dataset.key else None
    if spec is None:
        abort(404)
    output = BASE_DIR / 'data/item-icons' / f'{dataset_key}-{icon_id}.png'
    if output.is_file():
        return send_file(output, mimetype='image/png', max_age=0)
    with _ITEM_ICON_LOCK:
        if not output.exists():
            temporary = output.with_suffix('.tmp')
            temporary.parent.mkdir(parents=True,exist_ok=True)
            if not render_item(dataset.resources,addon_catalog().vanilla,spec,temporary):
                abort(404)
            temporary.replace(output)
    response = send_file(output,mimetype='image/png',max_age=0)
    response.headers['Cache-Control'] = 'private, no-store'
    return response
_ENTRIES_CACHE: Dict[str, Any] = {
    "csv_sig": None,
    "index_sig": None,
    "entries": [],
}
_MEDIA_CACHE: Dict[Tuple[str, str, Tuple[str, ...]], Tuple[str, str]] = {}
_ASSET_GROUP_DIRS_CACHE: Dict[Tuple[str, Tuple[str, ...]], List[Path]] = {}
_ASSET_CHILD_DIRS_CACHE: Dict[str, List[Path]] = {}
_ASSET_DIR_FILES_CACHE: Dict[Tuple[str, Tuple[str, ...]], List[Path]] = {}
_ASSET_NESTED_CACHE: Dict[Tuple[str, Tuple[str, ...]], Tuple[Dict[Tuple[str, str], Path], List[Path]]] = {}
_ASSET_SPECIES_DIR_TOKEN_CACHE: Dict[Tuple[str, Tuple[str, ...]], Dict[str, List[Path]]] = {}
_ASSET_SHALLOW_FILE_CACHE: Dict[
    Tuple[str, Tuple[str, ...], Tuple[str, ...]],
    Tuple[Dict[Tuple[str, str], Path], List[Path]],
] = {}
_MEDIA_CACHE_LOCK = threading.Lock()
_MEDIA_CACHE_FILE_LOCK = threading.Lock()
_MEDIA_WARMER_LOCK = threading.Lock()
_MEDIA_WARMER_THREAD: threading.Thread | None = None
_MEDIA_WARMER_TOKEN = 0
_MEDIA_WARMER_SIG: Tuple[Tuple[int, int] | None, Tuple[int, int] | None] | None = None
_MEDIA_RESOLVE_WORKERS = 8


def _site_asset_version() -> str:
    candidates = [
        BASE_DIR / "app.py",
        BASE_DIR / "static" / "css" / "style.css",
        BASE_DIR / "static" / "js" / "app.js",
        BASE_DIR / "static" / "js" / "addons.js",
        BASE_DIR / "static" / "service-worker.js",
        BASE_DIR / "static" / "manifest.webmanifest",
        BASE_DIR / "static" / "images" / "logo.png",
        BASE_DIR / "templates" / "base.html",
        CUSTOM_DIR / "site.toml",
    ]
    if SITE_CONFIG.logo_path is not None:
        candidates.append(SITE_CONFIG.logo_path)
    signatures = [(path.stat().st_mtime_ns, path.stat().st_size)
                  for path in candidates if path.exists()]
    return hashlib.sha256(repr(signatures).encode()).hexdigest()[:16]


SITE_ASSET_VERSION = _site_asset_version()

TYPE_ICON_FILES = {
    "normal": "Normal_icon.png",
    "fire": "Fire_icon.png",
    "water": "Water_icon.png",
    "electric": "Electric_icon.png",
    "grass": "Grass_icon.png",
    "ice": "Ice_icon.png",
    "fighting": "Fighting_icon.png",
    "poison": "Poison_icon.png",
    "ground": "Ground_icon.png",
    "flying": "Flying_icon.png",
    "psychic": "Psychic_icon.png",
    "bug": "Bug_icon.png",
    "rock": "Rock_icon.png",
    "ghost": "Ghost_icon.png",
    "dragon": "Dragon_icon.png",
    "dark": "Dark_icon.png",
    "steel": "Steel_icon.png",
    "fairy": "Fairy_icon.png",
    "stellar": "Stellar_icon.png",
    "unknown": "Unknown_icon.png",
}
TYPE_ICON_BASE_URL = "https://archives.bulbagarden.net/wiki/Special:Redirect/file/"
MOVE_CATEGORY_ICON_BASE_URL = "https://img.pokemondb.net/images/icons/"
SEARCH_SCOPES = ("all", "name", "type", "ability", "moves", "drops", "evolution", "region")
MOVE_LEARN_METHODS = (
    ("level", "Level-up"),
    ("tm", "TM"),
    ("egg", "Egg"),
    ("tutor", "Tutor"),
    ("special", "Special"),
    ("legacy", "Legacy"),
    ("evolution", "By evolution"),
    ("form_change", "Form change"),
    ("other", "Other"),
)
DEFAULT_MOVE_LEARN_METHODS = ("level", "tm", "egg", "evolution")
MOVE_BUCKET_METHODS = {
    "moves_level_items": "level",
    "moves_tm_items": "tm",
    "moves_egg_items": "egg",
    "moves_tutor_items": "tutor",
    "moves_other_items": "other",
}
STAT_FILTERS = [
    ("stat_hp", "HP", "stat_hp_min", "stat_hp_max"),
    ("stat_attack", "Attack", "stat_attack_min", "stat_attack_max"),
    ("stat_defense", "Defense", "stat_defense_min", "stat_defense_max"),
    ("stat_special_attack", "Sp. Attack", "stat_special_attack_min", "stat_special_attack_max"),
    ("stat_special_defense", "Sp. Defense", "stat_special_defense_min", "stat_special_defense_max"),
    ("stat_speed", "Speed", "stat_speed_min", "stat_speed_max"),
    ("stat_total", "BST", "bst_min", "bst_max"),
]
SORT_OPTIONS = [
    {"value": "name", "label": "A-Z"},
    {"value": "type", "label": "Type"},
    {"value": "bst", "label": "BST"},
    {"value": "dex", "label": "Dex #"},
]
SORT_KEYS = {option["value"] for option in SORT_OPTIONS}
SORT_DIRECTIONS = {"asc", "desc"}
DEFAULT_SORT_KEY = "name"
DEFAULT_SORT_DIR = "asc"
TYPE_ORDER = [
    "normal",
    "fighting",
    "flying",
    "poison",
    "ground",
    "rock",
    "bug",
    "ghost",
    "steel",
    "fire",
    "water",
    "grass",
    "electric",
    "psychic",
    "ice",
    "dragon",
    "dark",
    "fairy",
]
TYPE_SORT_RANK = {key: index for index, key in enumerate(TYPE_ORDER)}
TYPE_MAIN_COLORS = {
    "normal": "#A8A77A",
    "fire": "#EE8130",
    "water": "#6390F0",
    "electric": "#F7D02C",
    "grass": "#7AC74C",
    "ice": "#96D9D6",
    "fighting": "#C22E28",
    "poison": "#A33EA1",
    "ground": "#E2BF65",
    "flying": "#A98FF3",
    "psychic": "#F95587",
    "bug": "#A6B91A",
    "rock": "#B6A136",
    "ghost": "#735797",
    "dragon": "#6F35FC",
    "dark": "#705746",
    "steel": "#B7B7CE",
    "fairy": "#D685AD",
    "stellar": "#4fc5b3",
    "unknown": "#6ca892",
}
RIDE_STYLE_META = {
    ("land", "standard"): {"icon": "🐎", "label": "Land Standard"},
    ("land", "vehicle"): {"icon": "🚗", "label": "Land Vehicle"},
    ("liquid", "boat"): {"icon": "⛵", "label": "Liquid Boat"},
    ("liquid", "submarine"): {"icon": "🤿", "label": "Liquid Submarine"},
    ("liquid", "dolphin"): {"icon": "🐬", "label": "Liquid Dolphin"},
    ("air", "bird"): {"icon": "🦅", "label": "Air Bird"},
    ("air", "jet"): {"icon": "✈️", "label": "Air Jet"},
    ("air", "hover"): {"icon": "🛸", "label": "Air Hover"},
    ("air", "rocket"): {"icon": "🚀", "label": "Air Rocket"},
}
RIDE_CATEGORY_ORDER = {"land": 0, "liquid": 1, "air": 2}
RIDE_STYLE_ORDER = {
    "standard": 0,
    "vehicle": 1,
    "boat": 2,
    "submarine": 3,
    "dolphin": 4,
    "bird": 5,
    "jet": 6,
    "hover": 7,
    "rocket": 8,
}
RIDE_MISSING_VALUES = {"", "na", "n/a", "none", "null", "-", "notapplicable"}
RIDE_STYLE_JSON_FIELDS = [
    "ride_styles_json",
    "riding_styles_json",
    "ride_stats_json",
    "riding_stats_json",
    "rideStats",
    "riding",
]
RIDE_STYLE_FIELD_ALIASES = {
    "land": [
        "ride_land_style",
        "land_ride_style",
        "land_style",
        "landRideStyle",
        "rideLandStyle",
        "ride_style_land",
        "ride_land",
        "land_ride",
    ],
    "liquid": [
        "ride_liquid_style",
        "liquid_ride_style",
        "water_ride_style",
        "liquid_style",
        "water_style",
        "liquidRideStyle",
        "waterRideStyle",
        "rideLiquidStyle",
        "rideWaterStyle",
        "ride_style_liquid",
        "ride_style_water",
        "ride_liquid",
        "ride_water",
        "liquid_ride",
        "water_ride",
    ],
    "air": [
        "ride_air_style",
        "air_ride_style",
        "air_style",
        "airRideStyle",
        "rideAirStyle",
        "ride_style_air",
        "ride_air",
        "air_ride",
    ],
}
DEFAULT_RIDE_STYLE_ROWS = [
    ("Venusaur", "Base", "Standard", "", ""),
    ("Charizard", "Base", "Standard", "", "Bird"),
    ("Blastoise", "Base", "Standard", "Submarine", "Rocket"),
    ("Parasect", "Base", "Standard", "", ""),
    ("Arcanine", "Base", "Standard", "", ""),
    ("Dewgong", "Base", "Standard", "Dolphin", ""),
    ("Rhyhorn", "Base", "Standard", "", ""),
    ("Rhydon", "Base", "Standard", "", ""),
    ("Seaking", "Base", "", "Submarine", ""),
    ("Mr. Mime", "Base", "Standard", "", ""),
    ("Tauros", "Base", "Standard", "", ""),
    ("Tauros", "Paldea Aqua", "Standard", "Boat", ""),
    ("Tauros", "Paldea Blaze", "Standard", "", ""),
    ("Tauros", "Paldea Combat", "Standard", "", ""),
    ("Gyarados", "Base", "Standard", "Dolphin", "Jet"),
    ("Lapras", "Base", "Standard", "Boat", ""),
    ("Aerodactyl", "Base", "Standard", "", "Bird"),
    ("Articuno", "Base", "Standard", "", "Bird"),
    ("Zapdos", "Base", "Standard", "", "Bird"),
    ("Moltres", "Base", "Standard", "", "Bird"),
    ("Dragonite", "Base", "Standard", "Dolphin", "Jet"),
    ("Ariados", "Base", "Standard", "", ""),
    ("Girafarig", "Base", "Standard", "", ""),
    ("Forretress", "Base", "", "", "Hover"),
    ("Heracross", "Base", "Standard", "", "Bird"),
    ("Ursaring", "Base", "Standard", "", ""),
    ("Piloswine", "Base", "Standard", "", ""),
    ("Mantine", "Base", "Standard", "Dolphin", "Bird"),
    ("Lugia", "Base", "Standard", "Dolphin", "Bird"),
    ("Ho-Oh", "Base", "Standard", "", "Bird"),
    ("Slaking", "Base", "Standard", "", ""),
    ("Sharpedo", "Base", "", "Dolphin", ""),
    ("Wailmer", "Base", "Standard", "Submarine", ""),
    ("Wailord", "Base", "Standard", "Submarine", ""),
    ("Camerupt", "Base", "Standard", "", ""),
    ("Flygon", "Base", "Standard", "", "Bird"),
    ("Altaria", "Base", "Standard", "", "Bird"),
    ("Claydol", "Base", "", "", "Hover"),
    ("Tropius", "Base", "Standard", "", "Bird"),
    ("Relicanth", "Base", "", "Submarine", ""),
    ("Salamence", "Base", "Standard", "", "Bird"),
    ("Metagross", "Base", "Standard", "", "Hover"),
    ("Latias", "Base", "Standard", "", "Jet"),
    ("Latios", "Base", "Standard", "", "Jet"),
    ("Staraptor", "Base", "Standard", "", "Bird"),
    ("Bastiodon", "Base", "Standard", "", ""),
    ("Gastrodon", "Base", "Standard", "", ""),
    ("Drifblim", "Base", "", "", "Hover"),
    ("Honchkrow", "Base", "Standard", "", "Bird"),
    ("Bronzong", "Base", "", "", "Hover"),
    ("Garchomp", "Base", "Standard", "Boat", "Jet"),
    ("Magnezone", "Base", "", "", "Hover"),
    ("Lickilicky", "Base", "Standard", "", ""),
    ("Rhyperior", "Base", "Standard", "", ""),
    ("Togekiss", "Base", "Standard", "", "Jet"),
    ("Mamoswine", "Base", "Standard", "", ""),
    ("Dusknoir", "Base", "", "", "Hover"),
    ("Serperior", "Base", "Standard", "", ""),
    ("Zebstrika", "Base", "Standard", "", ""),
    ("Scolipede", "Base", "Standard", "", ""),
    ("Darmanitan", "Base", "Standard", "", ""),
    ("Crustle", "Base", "Standard", "", ""),
    ("Klinklang", "Base", "", "", "Hover"),
    ("Golurk", "Base", "Standard", "", "Rocket"),
    ("Bouffalant", "Base", "Standard", "", ""),
    ("Braviary", "Base", "Standard", "", "Bird"),
    ("Braviary", "Hisui", "Standard", "", "Bird"),
    ("Hydreigon", "Base", "Standard", "", "Bird"),
    ("Volcarona", "Base", "Standard", "", "Bird"),
    ("Skiddo", "Base", "Standard", "", ""),
    ("Gogoat", "Base", "Standard", "", ""),
    ("Tyrantrum", "Base", "Standard", "", ""),
    ("Noivern", "Base", "Standard", "", "Bird"),
    ("Mudsdale", "Base", "Standard", "", ""),
    ("Dhelmise", "Base", "Standard", "Submarine", ""),
    ("Corviknight", "Base", "Standard", "", "Bird"),
    ("Dragapult", "Base", "Standard", "Dolphin", "Jet"),
    ("Wyrdeer", "Base", "Standard", "", ""),
    ("Ursaluna", "Base", "Standard", "", ""),
    ("Sneasler", "Base", "Standard", "", ""),
    ("Kilowattrel", "Base", "Standard", "", "Bird"),
    ("Espathra", "Base", "Standard", "", ""),
    ("Revavroom", "Base", "Standard", "", ""),
    ("Cyclizar", "Base", "Standard", "", ""),
    ("Orthworm", "Base", "Standard", "", ""),
    ("Dondozo", "Base", "Standard", "Submarine", ""),
    ("Farigiraf", "Base", "Standard", "", ""),
    ("Dudunsparce", "Base", "Standard", "", ""),
    ("Dudunsparce", "Three Segment", "Standard", "", ""),
]


@app.context_processor
def inject_site_constants() -> Dict[str, str]:
    catalog = addon_catalog()
    selected = selected_addons()
    return {
        "site_name": SITE_CONFIG.name,
        "site_short_name": SITE_CONFIG.short_name,
        "site_description": SITE_CONFIG.description,
        "site_footer_text": SITE_CONFIG.footer_text,
        "site_socials": SITE_CONFIG.socials,
        "site_custom_logo": SITE_CONFIG.logo_path is not None,
        "site_theme_color": SITE_CONFIG.theme_color,
        "site_colors": SITE_CONFIG.colors,
        "site_logo_url": url_for("site_logo", v=SITE_ASSET_VERSION),
        "site_asset_version": SITE_ASSET_VERSION,
        "allow_addon_selection": SITE_CONFIG.allow_addon_selection,
        "configured_addons": catalog.addons,
        "enabled_addons": selected,
        "addon_warnings": catalog.warnings,
    }


@app.get("/site-logo.png")
def site_logo() -> Response:
    path = SITE_CONFIG.logo_path or BASE_DIR / "static" / "images" / "logo.png"
    response = send_file(path, mimetype="image/png", conditional=True)
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/static/manifest.webmanifest")
def site_manifest() -> Response:
    manifest = json.loads((BASE_DIR / "static" / "manifest.webmanifest").read_text(encoding="utf-8"))
    manifest.update(name=SITE_CONFIG.name, short_name=SITE_CONFIG.short_name,
                    description=SITE_CONFIG.description, theme_color=SITE_CONFIG.theme_color,
                    background_color=SITE_CONFIG.colors.get("bg", manifest["background_color"]))
    manifest["icons"][0]["src"] = url_for("site_logo", v=SITE_ASSET_VERSION)
    return Response(json.dumps(manifest), mimetype="application/manifest+json")


@app.route("/service-worker.js")
def service_worker() -> Response:
    worker_path = BASE_DIR / "static" / "service-worker.js"
    if not worker_path.exists():
        abort(404)
    response = Response(worker_path.read_text(encoding="utf-8"), mimetype="application/javascript")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Service-Worker-Allowed"] = "/"
    return response


@app.after_request
def set_cache_headers(response: Response) -> Response:
    if request.path == "/service-worker.js":
        return response
    if request.endpoint in {"site_logo", "site_manifest"}:
        response.headers["Cache-Control"] = "no-cache"
        return response
    if request.endpoint in {"pack_model", "dictionary_icon"} and response.status_code in {200, 304}:
        # Dataset and model hashes identify the bytes. Cache only in this browser;
        # HTML and selection APIs must still reflect the current addon cookie.
        response.headers["Cache-Control"] = "private, max-age=86400, immutable"
        return response
    if request.path.startswith("/static/"):
        if request.args.get("v"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "public, max-age=604800, stale-while-revalidate=86400"
    elif response.mimetype == "text/html" or request.path.startswith(("/api/", "/pack-assets/", "/pack-models/", "/item-icons/", "/dictionary-icons/", "/addons/")):
        response.headers["Cache-Control"] = "private, no-store"
        response.vary.add("Cookie")
    return response


def slugify(value: str) -> str:
    text = (value or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")


def _form_route_slug(value: str) -> str:
    """Return a non-empty route token, including for symbol-only form names."""
    text = (value or "").strip()
    slug = slugify(text)
    if slug:
        return slug

    named_symbols = {
        "!": "exclamation-mark",
        "?": "question-mark",
    }
    if text in named_symbols:
        return named_symbols[text]

    codepoints = "-".join(f"{ord(character):x}" for character in text)
    return f"symbols-{codepoints}" if codepoints else "base"


def _entry_route_slug(species_slug: str, form_slug: str) -> str:
    return f"{species_slug}-{form_slug}".strip("-")


def _parse_json_list(raw: str) -> List[Dict[str, Any]]:
    text = (raw or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _parse_json_string_list(raw: str) -> List[str]:
    text = (raw or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except Exception:
        parsed = [text]
    if not isinstance(parsed, list):
        return []
    out: List[str] = []
    seen: set[str] = set()
    for item in parsed:
        value = str(item or "").strip()
        if not value:
            continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(value)
    return out


@functools.lru_cache(maxsize=16384)
def _norm_lookup_id(value: str) -> str:
    text = strip_resource_namespace(value).lower()
    return re.sub(r"[^a-z0-9]", "", text)


def _normalize_type_name(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    lower = text.lower()
    if lower in {"???", "unknown"}:
        return "Unknown"
    return text.title()


@functools.lru_cache(maxsize=128)
def _build_type_meta(value: str) -> Dict[str, str]:
    name = _normalize_type_name(value)
    if not name:
        return {"name": "", "key": "", "icon": "", "color": ""}
    key = _norm_lookup_id(name)
    if not key:
        key = "unknown"
    icon_file = TYPE_ICON_FILES.get(key, TYPE_ICON_FILES["unknown"])
    icon_url = f"{TYPE_ICON_BASE_URL}{icon_file}"
    return {"name": name, "key": key, "icon_url": icon_url, "color": TYPE_MAIN_COLORS.get(key, TYPE_MAIN_COLORS["unknown"])}


def _normalize_ride_category(value: Any) -> str:
    key = _norm_lookup_id(str(value or ""))
    if key in {"land", "ground"}:
        return "land"
    if key in {"liquid", "liquids", "water", "waters"}:
        return "liquid"
    if key in {"air", "flying", "flight"}:
        return "air"
    return ""


def _normalize_ride_style(value: Any) -> str:
    key = _norm_lookup_id(str(value or ""))
    if key in RIDE_MISSING_VALUES:
        return ""
    aliases = {
        "standard": "standard",
        "horse": "standard",
        "vehicle": "vehicle",
        "boat": "boat",
        "submarine": "submarine",
        "sub": "submarine",
        "dolphin": "dolphin",
        "bird": "bird",
        "jet": "jet",
        "hover": "hover",
        "hovering": "hover",
        "rocket": "rocket",
    }
    return aliases.get(key, "")


def _split_ride_behaviour_key(value: Any) -> Tuple[str, str]:
    text = str(value or "").strip().lower().replace("\\", "/")
    if ":" in text:
        text = text.split(":", 1)[1]
    if "/" not in text:
        return ("", "")
    parts = [part for part in text.split("/") if part]
    if len(parts) < 2:
        return ("", "")
    return (_normalize_ride_category(parts[-2]), _normalize_ride_style(parts[-1]))


def _append_ride_style_pair(pairs: List[Tuple[str, str]], category: Any, style: Any) -> None:
    category_key = _normalize_ride_category(category)
    style_text = str(style or "").strip()
    parsed_category, parsed_style = _split_ride_behaviour_key(style_text)
    if parsed_style:
        if not category_key:
            category_key = parsed_category
        style_text = parsed_style
    style_key = _normalize_ride_style(style_text)
    compact_style = _norm_lookup_id(style_text)

    if category_key and not style_key:
        prefixes = [category_key]
        if category_key == "liquid":
            prefixes.append("water")
        for prefix in prefixes:
            if compact_style.startswith(prefix):
                style_key = _normalize_ride_style(compact_style[len(prefix) :])
                if style_key:
                    break

    if not category_key or not style_key:
        compact = _norm_lookup_id(style_text or str(category or ""))
        for candidate_category, candidate_style in RIDE_STYLE_META:
            category_alias = "water" if candidate_category == "liquid" else candidate_category
            if compact in {
                f"{candidate_category}{candidate_style}",
                f"{category_alias}{candidate_style}",
                f"{candidate_style}{candidate_category}",
                f"{candidate_style}{category_alias}",
            }:
                category_key = candidate_category
                style_key = candidate_style
                break

    if (category_key, style_key) in RIDE_STYLE_META:
        pairs.append((category_key, style_key))


def _ride_style_items(pairs: List[Tuple[str, str]]) -> List[Dict[str, str]]:
    latest_by_category: Dict[str, str] = {}
    for category_key, style_key in pairs:
        if (category_key, style_key) in RIDE_STYLE_META:
            latest_by_category[category_key] = style_key

    items: List[Dict[str, str]] = []
    for category_key, style_key in latest_by_category.items():
        key = (category_key, style_key)
        meta = RIDE_STYLE_META.get(key)
        if not meta:
            continue
        items.append(
            {
                "category": category_key,
                "style": style_key,
                "label": meta["label"],
                "icon": meta["icon"],
            }
        )
    items.sort(
        key=lambda item: (
            RIDE_CATEGORY_ORDER.get(item["category"], 99),
            RIDE_STYLE_ORDER.get(item["style"], 99),
        )
    )
    return items


def _row_value(row: Dict[str, str], candidate_keys: List[str]) -> str:
    compact_row = None
    for key in candidate_keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
        if compact_row is None:
            compact_row = getattr(row, "compact_values", None)
            if compact_row is None:
                compact_row = {re.sub(r"[^a-z0-9]", "", str(name or "").lower()): item
                               for name, item in row.items()}
        compact_key = re.sub(r"[^a-z0-9]", "", key.lower())
        value = compact_row.get(compact_key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _parse_ride_style_text(pairs: List[Tuple[str, str]], value: Any) -> None:
    text = str(value or "").strip()
    if not text or _norm_lookup_id(text) in RIDE_MISSING_VALUES:
        return
    chunks = [chunk.strip() for chunk in re.split(r"[;,|/]+", text) if chunk.strip()]
    for chunk in chunks or [text]:
        if ":" in chunk:
            category, style = chunk.split(":", 1)
            _append_ride_style_pair(pairs, category, style)
        else:
            _append_ride_style_pair(pairs, "", chunk)


def _parse_ride_styles_json(pairs: List[Tuple[str, str]], raw: Any) -> None:
    text = str(raw or "").strip()
    if not text:
        return
    try:
        parsed = json.loads(text)
    except Exception:
        try:
            parsed = ast.literal_eval(text)
        except Exception:
            _parse_ride_style_text(pairs, text)
            return

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            riding_value = value.get("riding")
            if isinstance(riding_value, (dict, list, str)):
                walk(riding_value)

            behaviours = value.get("behaviours")
            if isinstance(behaviours, dict):
                for category, behaviour in behaviours.items():
                    if isinstance(behaviour, dict):
                        _append_ride_style_pair(
                            pairs,
                            category,
                            behaviour.get("key") or behaviour.get("style") or behaviour.get("rideStyle"),
                        )
                    else:
                        _append_ride_style_pair(pairs, category, behaviour)

            behaviour = value.get("behaviour")
            if isinstance(behaviour, dict):
                _append_ride_style_pair(
                    pairs,
                    behaviour.get("category") or behaviour.get("terrain") or behaviour.get("type"),
                    behaviour.get("key") or behaviour.get("style") or behaviour.get("rideStyle"),
                )
            elif isinstance(behaviour, str):
                _append_ride_style_pair(pairs, "", behaviour)

            category = value.get("category") or value.get("terrain") or value.get("environment") or value.get("type")
            style = (
                value.get("style")
                or value.get("ride_style")
                or value.get("rideStyle")
                or value.get("ride_type")
                or value.get("rideType")
                or value.get("key")
            )
            if category and style:
                _append_ride_style_pair(pairs, category, style)
            elif style:
                _append_ride_style_pair(pairs, "", style)

            for category_key, aliases in RIDE_STYLE_FIELD_ALIASES.items():
                style_value = _row_value(value, aliases)
                if style_value:
                    _append_ride_style_pair(pairs, category_key, style_value)

            for nested in value.values():
                if isinstance(nested, (dict, list)):
                    walk(nested)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, str):
            _parse_ride_style_text(pairs, value)

    walk(parsed)


def _parse_raw_payload_ride_styles(pairs: List[Tuple[str, str]], raw: Any) -> None:
    text = str(raw or "").strip()
    if not text:
        return
    try:
        payloads = json.loads(text)
    except Exception:
        return
    if isinstance(payloads, dict):
        payloads = [payloads]
    if not isinstance(payloads, list):
        return
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        riding = payload.get("riding")
        if isinstance(riding, (dict, list, str)):
            _parse_ride_styles_json(pairs, _json_dumps_for_parse(riding))


def _json_dumps_for_parse(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:
        return ""


@functools.cache
def _default_ride_style_overrides() -> Dict[Tuple[str, str], Tuple[Tuple[str, str], ...]]:
    overrides: Dict[Tuple[str, str], Tuple[Tuple[str, str], ...]] = {}
    for species, form, land_style, liquid_style, air_style in DEFAULT_RIDE_STYLE_ROWS:
        pairs: List[Tuple[str, str]] = []
        _append_ride_style_pair(pairs, "land", land_style)
        _append_ride_style_pair(pairs, "liquid", liquid_style)
        _append_ride_style_pair(pairs, "air", air_style)
        if pairs:
            overrides[(_norm_lookup_id(species), _norm_lookup_id(form or "Base") or "base")] = tuple(pairs)
    return overrides


def _extract_ride_styles(row: Dict[str, str], species: str, form: str) -> List[Dict[str, str]]:
    pairs: List[Tuple[str, str]] = []
    for key in RIDE_STYLE_JSON_FIELDS:
        _parse_ride_styles_json(pairs, _row_value(row, [key]))
    _parse_raw_payload_ride_styles(pairs, _row_value(row, ["raw_species_payloads_json"]))
    _parse_raw_payload_ride_styles(pairs, _row_value(row, ["raw_form_payloads_json"]))
    for category_key, aliases in RIDE_STYLE_FIELD_ALIASES.items():
        style = _row_value(row, aliases)
        if style:
            _append_ride_style_pair(pairs, category_key, style)

    if not pairs:
        default_pairs = _default_ride_style_overrides().get(
            (_norm_lookup_id(species), _norm_lookup_id(form or "Base") or "base"),
            (),
        )
        pairs.extend(default_pairs)
    return _ride_style_items(pairs)


def _extract_ride_seats(row: Dict[str, str]) -> int | None:
    explicit = _row_value(row, ["ride_seats", "seat_count"])
    if explicit:
        try:
            return max(0, int(explicit))
        except ValueError:
            pass
    count = None
    for key in ("raw_species_payloads_json", "raw_form_payloads_json"):
        for payload in _parse_json_list(row.get(key) or ""):
            riding = payload.get("riding") if isinstance(payload, dict) else None
            if isinstance(riding, dict) and isinstance(riding.get("seats"), list):
                count = len(riding["seats"])
    return count


def _format_species_measurement(value: Any, unit: str) -> str:
    """Convert decimeters/hectograms from the CSV to meters/kilograms."""
    try:
        measurement = Decimal(str(value))
    except InvalidOperation:
        return "Unknown"
    if not measurement.is_finite() or measurement <= 0:
        return "Unknown"
    metric = format(measurement / 10, "f")
    if "." in metric:
        metric = metric.rstrip("0").rstrip(".")
    return f"{metric} {unit}"


def _normalize_search_text(value: Any) -> str:
    return _normalize_search_string(str(value or ""))


@functools.lru_cache(maxsize=32768)
def _normalize_search_string(value: str) -> str:
    text = value.lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _compact_search_text(value: Any) -> str:
    return _compact_search_string(str(value or ""))


@functools.lru_cache(maxsize=32768)
def _compact_search_string(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _search_tokens(value: Any) -> List[str]:
    normalized = _normalize_search_text(value)
    return [token for token in normalized.split() if token]


def _build_search_scope(parts: List[str]) -> Dict[str, Any]:
    cleaned_parts = tuple(str(part or "").strip() for part in parts if str(part or "").strip())
    return _cached_search_scope(cleaned_parts)


@functools.lru_cache(maxsize=16384)
def _cached_search_part(value: str) -> tuple[Dict[str, str], frozenset[str]]:
    # Repeated move names, methods and species tokens share read-only parts.
    text = _normalize_search_text(value)
    compact = _compact_search_text(value)
    return {"text": text, "compact": compact}, frozenset(text.split())


@functools.lru_cache(maxsize=8192)
def _cached_search_scope(cleaned_parts: tuple[str, ...]) -> Dict[str, Any]:
    # These scopes are read-only. Forms and addon combinations can share the
    # same move/type/ability scopes while keeping their own combined scope.
    text = _normalize_search_text(" ".join(cleaned_parts))
    compact_parts: List[str] = []
    tokens: set[str] = set()
    normalized_parts: List[Dict[str, str]] = []

    for part in cleaned_parts:
        normalized, part_tokens = _cached_search_part(part)
        part_text, part_compact = normalized["text"], normalized["compact"]
        if part_compact:
            compact_parts.append(part_compact)
        if part_text or part_compact:
            normalized_parts.append(normalized)
        tokens.update(part_tokens)

    return {
        "text": text,
        "compact": " ".join(compact_parts),
        "tokens": tokens,
        "parts": normalized_parts,
    }


def _merge_search_scopes(fields: List[Dict[str, Any]]) -> Dict[str, Any]:
    tokens: set[str] = set()
    parts: List[Dict[str, str]] = []
    for field in fields:
        tokens.update(field.get("tokens", set()))
        parts.extend(field.get("parts", []))
    return {
        "text": " ".join(field.get("text", "") for field in fields if field.get("text")),
        "compact": " ".join(field.get("compact", "") for field in fields if field.get("compact")),
        "tokens": tokens,
        "parts": parts,
    }


def _fuzzy_threshold(value: str) -> float:
    if len(value) <= 3:
        return 1.0
    if len(value) <= 5:
        return 0.88
    return 0.82


def _token_matches_search(token: str, candidate_tokens: set[str], allow_fuzzy: bool = True) -> bool:
    if token in candidate_tokens:
        return True
    for candidate in candidate_tokens:
        if candidate.startswith(token):
            return True
        if allow_fuzzy and len(token) > 3 and len(candidate) > 3:
            if SequenceMatcher(None, token, candidate).ratio() >= _fuzzy_threshold(token):
                return True
    return False


def _search_score(
    query: str,
    field: Dict[str, Any],
    allow_fuzzy: bool = True,
    allow_token_match: bool = True,
) -> int:
    query_text = _normalize_search_text(query)
    query_compact = _compact_search_text(query)
    query_tokens = _search_tokens(query)
    if not query_text and not query_compact:
        return 0

    field_text = field.get("text", "")
    field_compact = field.get("compact", "")

    if query_text and query_text in field_text:
        return 100
    if query_compact and query_compact in field_compact:
        return 96

    if allow_token_match and query_tokens and all(
        _token_matches_search(token, field.get("tokens", set()), allow_fuzzy=allow_fuzzy)
        for token in query_tokens
    ):
        return 86

    if allow_fuzzy and len(query_compact) >= 4:
        best_ratio = 0.0
        for part in field.get("parts", []):
            part_compact = part.get("compact", "")
            if len(part_compact) < 3:
                continue
            if query_compact in part_compact or part_compact in query_compact:
                best_ratio = max(best_ratio, 0.9)
                continue
            best_ratio = max(best_ratio, SequenceMatcher(None, query_compact, part_compact).ratio())
        if best_ratio >= _fuzzy_threshold(query_compact):
            return int(72 + (best_ratio * 12))

    return 0


def _normalize_move_category(value: str) -> str:
    text = (value or "").strip().lower()
    if text in {"physical", "special", "status"}:
        return text.title()
    return "-"


@functools.lru_cache(maxsize=32)
def _build_move_category_meta(value: str) -> Dict[str, str]:
    category = _normalize_move_category(value)
    if category == "-":
        return {"name": "-", "key": "", "icon_url": ""}
    key = category.lower()
    return {
        "name": category,
        "key": key,
        "icon_url": f"{MOVE_CATEGORY_ICON_BASE_URL}move-{key}.png",
    }


def _file_signature(path: Path) -> Tuple[int, int] | None:
    try:
        stat = path.stat()
    except Exception:
        return None
    return (int(stat.st_mtime_ns), int(stat.st_size))


@functools.lru_cache(maxsize=1)
def _load_move_ability_index() -> Dict[str, Dict[str, Dict[str, str]]]:
    if not INDEX_PATH.exists():
        return {"moves": {}, "abilities": {}}
    try:
        payload = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"moves": {}, "abilities": {}}
    moves = payload.get("moves")
    abilities = payload.get("abilities")
    return {
        "moves": moves if isinstance(moves, dict) else {},
        "abilities": abilities if isinstance(abilities, dict) else {},
    }


@functools.lru_cache(maxsize=8192)
def _move_list_ids(raw: str) -> tuple[str, ...]:
    result = set()
    for item in _parse_json_list(raw):
        move = (item.get("move") or "").strip()
        if ":" in move:
            _prefix, rest = move.split(":", 1)
            if rest:
                move = rest.strip()
        if move:
            result.add(_norm_lookup_id(move))
    return tuple(sorted(result))


class _ReadOnlyMove(dict):
    """Cached move records can be shared by forms and addon selections."""
    __slots__ = ()

    def _immutable(self, *args, **kwargs):
        raise TypeError('Cached move details are read-only')

    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = __ior__ = _immutable

    def __deepcopy__(self, memo):
        return self


def _parse_moves_list(raw: str, move_index: Dict[str, Dict[str, str]], *, shared=False) -> List[Dict[str, str]]:
    metadata = tuple(_cached_move_metadata(move, tuple(sorted(move_index.get(move, {}).items())))
                     for move in _move_list_ids(raw))
    # Cache by the metadata actually used by this learnset. Unrelated custom
    # moves must not invalidate every species when an addon is toggled.
    items = _cached_moves_list(raw, metadata)
    return list(items) if shared else [dict(item) for item in items]


@functools.lru_cache(maxsize=4096)
def _cached_move_metadata(move: str, values: tuple) -> tuple:
    # Share metadata across learnsets; keying by its values keeps addon selections
    # independent even when they give the same move different stats or names.
    return move, values


@functools.lru_cache(maxsize=16384)
def _cached_move_details(move: str, level: str, learn_method: str, metadata: tuple) -> Dict[str, Any]:
    meta = dict(metadata)
    lookup_move = move.split(":", 1)[-1].strip() or move
    display_name = (meta.get("name") or lookup_move).strip() or lookup_move
    type_name = (meta.get("type") or "-").strip() or "-"
    type_meta = _build_type_meta(type_name)
    category_meta = _build_move_category_meta((meta.get("category") or "-").strip() or "-")
    power_raw = (meta.get("power") or "-").strip() or "-"
    accuracy_raw = (meta.get("accuracy") or "-").strip() or "-"
    return _ReadOnlyMove({
        "move": move,
        "display_name": display_name,
        "learn_method": learn_method,
        "level": level,
        "type": type_name,
        "type_meta": type_meta,
        "category": category_meta["name"],
        "category_meta": category_meta,
        "power": power_raw,
        "power_display": "-" if power_raw in {"0", "0.0"} else power_raw,
        "accuracy": accuracy_raw,
        "accuracy_display": "-" if accuracy_raw.lower() in {"infinite", "inf", "infinity", "true"} else accuracy_raw,
        "tm": (meta.get("tm") or "").strip(),
        "description": (meta.get("description") or "").strip(),
    })


@functools.lru_cache(maxsize=4096)
def _cached_moves_list(raw: str, metadata: tuple) -> tuple:
    move_index = {move: dict(values) for move, values in metadata}
    return tuple(_parse_moves_list_uncached(raw, move_index))


def _parse_moves_list_uncached(raw: str, move_index: Dict[str, Dict[str, str]]) -> List[Dict[str, str]]:
    items = _parse_json_list(raw)
    out: List[Dict[str, str]] = []
    for item in items:
        move = (item.get("move") or "").strip()
        level = (item.get("level") or "").strip()
        if move:
            learn_method = (
                item.get("method")
                or item.get("learn_method")
                or item.get("learnMethod")
                or ""
            ).strip()
            lookup_move = move
            if ":" in move:
                prefix, rest = move.split(":", 1)
                if rest:
                    if not learn_method:
                        learn_method = prefix.strip()
                    lookup_move = rest.strip()

            move_id = _norm_lookup_id(lookup_move)
            metadata = _cached_move_metadata(move_id, tuple(sorted(move_index.get(move_id, {}).items())))[1]
            out.append(_cached_move_details(move, level, learn_method, metadata))
    return out


def _pretty_json_text(raw: Any) -> str:
    text = (raw or "").strip() if isinstance(raw, str) else ""
    if not text:
        return "{}"
    try:
        parsed = json.loads(text)
    except Exception:
        return text
    return json.dumps(parsed, ensure_ascii=False, indent=2, sort_keys=True)


def _format_condition_value(value: Any, indent: int = 0) -> List[str]:
    pad = "  " * indent
    lines: List[str] = []
    if isinstance(value, dict):
        if not value:
            return [f"{pad}(none)"]
        for key in sorted(value.keys()):
            sub = value[key]
            if isinstance(sub, (dict, list)):
                lines.append(f"{pad}{key}:")
                lines.extend(_format_condition_value(sub, indent + 1))
            else:
                lines.append(f"{pad}{key}: {sub}")
        return lines
    if isinstance(value, list):
        if not value:
            return [f"{pad}(none)"]
        for item in value:
            if isinstance(item, (dict, list)):
                lines.append(f"{pad}-")
                lines.extend(_format_condition_value(item, indent + 1))
            else:
                lines.append(f"{pad}- {item}")
        return lines
    return [f"{pad}{value}"]


def _format_conditions_text(raw: Any) -> str:
    text = (raw or "").strip() if isinstance(raw, str) else ""
    if not text:
        return "(none)"
    try:
        parsed = json.loads(text)
    except Exception:
        return text
    lines = _format_condition_value(parsed, 0)
    return "\n".join(lines)


def _format_presets_text(raw: Any) -> str:
    text = (raw or "").strip() if isinstance(raw, str) else ""
    if not text:
        return "None"
    if text in {"[]", "{}"}:
        return "None"
    try:
        parsed = json.loads(text)
    except Exception:
        try:
            parsed = ast.literal_eval(text)
        except Exception:
            return text
    if isinstance(parsed, list):
        vals = [str(v).strip() for v in parsed if str(v).strip()]
        return ", ".join(vals) if vals else "None"
    if isinstance(parsed, dict):
        if not parsed:
            return "None"
        return ", ".join(f"{k}={v}" for k, v in parsed.items())
    return str(parsed)


def _humanize_evolution_label(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    text = text.replace("_", " ").replace("-", " ")
    return " ".join(part.capitalize() for part in text.split())


def _format_evolution_requirements(raw: Any) -> List[Dict[str, Any]]:
    if isinstance(raw, dict):
        items: List[Any] = [raw]
    elif isinstance(raw, list):
        items = raw
    else:
        text = (raw or "").strip() if isinstance(raw, str) else ""
        items = [{"variant": "requirement", "value": text}] if text else []

    out: List[Dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict):
            label = _humanize_evolution_label(
                (item.get("variant") or item.get("type") or item.get("method") or "Requirement")
            )
            details: List[Dict[str, str]] = []
            for key, value in item.items():
                key_norm = re.sub(r"[^a-z0-9]", "", str(key).lower())
                if key in {"id", "variant", "type", "method"} or key.startswith("__"):
                    continue
                display_override = str(item.get(f"__display_{key}") or "").strip()
                tooltip_text = str(item.get(f"__tooltip_{key}") or "").strip()
                if isinstance(value, list):
                    val_text = ", ".join(str(v).strip() for v in value if str(v).strip())
                elif isinstance(value, dict):
                    val_text = ", ".join(f"{k}: {str(v).strip()}" for k, v in value.items() if str(v).strip())
                else:
                    val_text = str(value).strip()
                if display_override:
                    val_text = display_override
                if val_text:
                    detail_label = _humanize_evolution_label(key) or key
                    details.append(
                        {
                            "text": f"{detail_label}: {val_text}",
                            "tooltip": tooltip_text,
                        }
                    )
            if details:
                out.append({"label": label or "Requirement", "details": details})
        else:
            text = str(item).strip()
            if text:
                out.append({"label": "Requirement", "details": [{"text": text, "tooltip": ""}]})
    return out


def _evolution_requirement_items(raw: Any) -> List[Dict[str, Any]]:
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    text = (raw or "").strip() if isinstance(raw, str) else ""
    return [{"variant": "requirement", "value": text}] if text else []


def _friendly_evolution_value(value: Any) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, list):
        return ", ".join(_friendly_evolution_value(item) for item in value if str(item).strip())
    if isinstance(value, dict):
        return ", ".join(
            f"{_humanize_evolution_label(str(key))}: {_friendly_evolution_value(item)}"
            for key, item in value.items()
            if str(item).strip()
        )

    text = str(value or "").strip()
    if not text:
        return ""
    token = text.lstrip("#")
    if ":" in token:
        token = token.split(":", 1)[1]
    token = token.rsplit("/", 1)[-1]
    replacements = {
        "defence": "Defense",
        "is_end": "The End",
        "is_nether": "The Nether",
        "is_overworld": "The Overworld",
    }
    if token.lower() in replacements:
        return replacements[token.lower()]
    return _humanize_evolution_label(token)


def _friendly_evolution_item(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("{") and text.endswith("}"):
        try:
            payload = ast.literal_eval(text)
        except Exception:
            payload = None
        if isinstance(payload, dict):
            item_name = _friendly_evolution_value(payload.get("item"))
            custom_data = (
                payload.get("components", {}).get("minecraft:custom_data", {})
                if isinstance(payload.get("components"), dict)
                else {}
            )
            evolves_to = _friendly_evolution_value(custom_data.get("evolves_to")) if isinstance(custom_data, dict) else ""
            if item_name and evolves_to:
                return f"{item_name} ({evolves_to})"
            if item_name:
                return item_name
    return _friendly_evolution_value(text)


def _friendly_evolution_property(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    parts: List[str] = []
    for token in text.split():
        if "=" not in token:
            parts.append(_friendly_evolution_value(token))
            continue
        key, raw_value = token.split("=", 1)
        key_label = _humanize_evolution_label(key)
        value_label = _friendly_evolution_value(raw_value)
        if key.lower() == "gender":
            parts.append(value_label)
        elif key.lower() == "type":
            parts.append(f"{value_label}-type")
        elif key.lower() == "nature":
            parts.append(f"{value_label} nature")
        elif key.lower() == "held_item":
            parts.append(f"holding {_friendly_evolution_item(raw_value)}")
        else:
            parts.append(f"{key_label}: {value_label}")
    return " · ".join(part for part in parts if part)


def _evolution_method_meta(method: Any) -> Dict[str, str]:
    raw = str(method or "").strip()
    normalized = re.sub(r"[^a-z0-9]+", " ", raw.lower()).strip()
    labels = {
        "item interact": ("Use item", "item"),
        "level up": ("Level up", "level"),
        "trade": ("Trade", "trade"),
        "composite": ("Special", "special"),
        "evolution": ("Special", "special"),
    }
    label, kind = labels.get(normalized, (raw or "Special", normalized.replace(" ", "-") or "special"))
    return {"label": label, "kind": re.sub(r"[^a-z0-9-]", "", kind) or "special"}


def _compact_evolution_requirements(
    raw: Any,
    move_index: Dict[str, Dict[str, str]] | None = None,
) -> List[Dict[str, str]]:
    chips: List[Dict[str, str]] = []
    seen: set[Tuple[str, str]] = set()
    resolved_move_index = (
        move_index
        if isinstance(move_index, dict)
        else _load_move_ability_index().get("moves", {})
    )

    def add(text: Any, tooltip: Any = "", kind: str = "condition", item_meta: Any = None,
            *, move_id: str = "", display_name: str = "") -> None:
        display = str(text or "").strip()
        title = str(tooltip or "").strip()
        if not display:
            return
        token = (display.lower(), title.lower())
        if token in seen:
            return
        seen.add(token)
        chips.append(
            {
                "text": display,
                "tooltip": title,
                "kind": re.sub(r"[^a-z0-9-]", "", kind.lower()) or "condition",
            }
        )
        if isinstance(item_meta, dict):
            chips[-1].update(icon_url=item_meta.get("icon_url", ""), item_id=_item_reference_key(item_meta),
                             display_name=item_meta.get("display_name") or display)
        if move_id:
            chips[-1].update(move_id=move_id, display_name=display_name)

    for item in _evolution_requirement_items(raw):
        variant = str(item.get("variant") or item.get("method") or item.get("type") or "requirement").strip().lower()
        handled = {"id", "variant", "method"}

        def display_value(key: str) -> str:
            override = str(item.get(f"__display_{key}") or "").strip()
            return override or _friendly_evolution_value(item.get(key))

        def tooltip_value(key: str, prefix: str = "") -> str:
            override = str(item.get(f"__tooltip_{key}") or "").strip()
            raw_value = str(item.get(key) or "").strip()
            if override and raw_value:
                return f"{override} ({raw_value})"
            if override:
                return override
            if raw_value and prefix:
                return f"{prefix}: {raw_value}"
            return raw_value

        def move_value(key: str = "move") -> Tuple[str, str]:
            raw_move = str(item.get(key) or "").strip()
            meta = resolved_move_index.get(_norm_lookup_id(raw_move), {})
            display = (
                str(meta.get("name") or "").strip()
                or str(item.get(f"__display_{key}") or "").strip()
                or _friendly_evolution_value(raw_move)
            )
            tooltip = (
                str(meta.get("description") or "").strip()
                or str(item.get(f"__tooltip_{key}") or "").strip()
                or display
            )
            return display, tooltip

        if variant == "level" and str(item.get("minLevel") or "").strip():
            level = str(item.get("minLevel")).strip()
            add(f"Lv. {level}+", f"Minimum level: {level}", "level")
            handled.add("minLevel")
        elif variant == "friendship" and str(item.get("amount") or "").strip():
            amount = str(item.get("amount")).strip()
            add(f"Friendship {amount}+", f"Minimum friendship: {amount}", "friendship")
            handled.add("amount")
            if str(item.get("minLevel") or "").strip():
                level = str(item.get("minLevel")).strip()
                add(f"Lv. {level}+", f"Minimum level: {level}", "level")
                handled.add("minLevel")
        elif variant == "item_interact":
            context = display_value("requiredContext")
            meta = item.get("__item_requiredContext")
            add(context, f"Use {context}" if meta else tooltip_value("requiredContext", "Item"), "item", meta)
            handled.add("requiredContext")
        elif variant == "held_item":
            meta = item.get("__item_itemCondition")
            held_item = ((meta.get("display_name") if isinstance(meta, dict) else None)
                         or _friendly_evolution_item(item.get("itemCondition")))
            add(f"Hold {held_item}" if held_item else "", f"Hold {held_item}" if meta else tooltip_value("itemCondition", "Held item"), "item", meta)
            handled.add("itemCondition")
        elif variant == "time_range":
            time_range = _friendly_evolution_value(item.get("range"))
            add(time_range, f"Time: {item.get('range')}", "time")
            handled.add("range")
        elif variant == "properties":
            target = _friendly_evolution_property(item.get("target"))
            add(target, tooltip_value("target", "Properties"), "property")
            handled.add("target")
        elif variant == "property_range":
            feature = _friendly_evolution_value(item.get("feature"))
            value_range = str(item.get("range") or "").strip().replace("-", "–")
            add(f"{feature}: {value_range}", f"{item.get('feature')}: {item.get('range')}", "property")
            handled.update({"feature", "range"})
        elif variant == "has_move":
            move, move_tooltip = move_value()
            add(f"Know {move}" if move else "", move_tooltip, "move",
                move_id=_move_filter_key(str(item.get("move") or "")), display_name=move)
            handled.add("move")
        elif variant == "has_move_type":
            move_type = _friendly_evolution_value(item.get("type"))
            add(f"Know a {move_type}-type move" if move_type else "", tooltip_value("type", "Move type"), "move")
            handled.add("type")
        elif variant == "use_move":
            move, move_tooltip = move_value()
            amount = str(item.get("amount") or "").strip()
            add(f"Use {move} ×{amount}" if move and amount else f"Use {move}", move_tooltip, "move",
                move_id=_move_filter_key(str(item.get("move") or "")), display_name=move)
            handled.update({"move", "amount"})
        elif variant == "blocks_traveled":
            amount = str(item.get("amount") or "").strip()
            try:
                amount = f"{int(float(amount)):,}"
            except Exception:
                pass
            add(f"Travel {amount} blocks", f"Blocks traveled: {item.get('amount')}", "distance")
            handled.add("amount")
        elif variant == "party_member":
            target = _friendly_evolution_property(item.get("target"))
            contains = item.get("contains", True)
            prefix = "Party includes" if contains is not False else "Party excludes"
            add(f"{prefix} {target}" if target else "", tooltip_value("target", "Party requirement"), "party")
            handled.update({"target", "contains"})
        elif variant == "biome":
            for key, prefix in (
                ("biomeCondition", "In"),
                ("biomeConditions", "In"),
                ("biomeAnticondition", "Outside"),
            ):
                if item.get(key):
                    add(f"{prefix} {_friendly_evolution_value(item.get(key))}", tooltip_value(key, "Biome"), "location")
                    handled.add(key)
        elif variant == "structure":
            for key, prefix in (("structureCondition", "Near"), ("structureAnticondition", "Away from")):
                if item.get(key):
                    add(f"{prefix} {_friendly_evolution_value(item.get(key))}", tooltip_value(key, "Structure"), "location")
                    handled.add(key)
        elif variant == "weather" and "isRaining" in item:
            add("Rain" if item.get("isRaining") else "Clear weather", "Weather requirement", "weather")
            handled.add("isRaining")
        elif variant == "moon_phase":
            phase = _friendly_evolution_value(item.get("moonPhase"))
            add(phase, tooltip_value("moonPhase", "Moon phase"), "time")
            handled.add("moonPhase")
        elif variant == "lunar_event":
            event = _friendly_evolution_value(item.get("lunarEvent"))
            add(event, tooltip_value("lunarEvent", "Lunar event"), "time")
            handled.add("lunarEvent")
        elif variant == "sereneseasons":
            seasons = _friendly_evolution_value(item.get("sereneSeasons"))
            add(seasons, tooltip_value("sereneSeasons", "Season"), "season")
            handled.add("sereneSeasons")
        elif variant == "advancement":
            advancement = display_value("requiredAdvancement")
            add(f"Advancement: {advancement}", tooltip_value("requiredAdvancement", "Advancement"), "advancement")
            handled.add("requiredAdvancement")
        elif variant == "trade":
            partner = _friendly_evolution_value(item.get("requiredContext"))
            add(f"Trade with {partner}" if partner else "Trade", tooltip_value("requiredContext", "Trade partner"), "trade")
            handled.add("requiredContext")
        elif variant == "defeat":
            amount = str(item.get("amount") or "").strip()
            target = _friendly_evolution_property(item.get("target"))
            add(f"Defeat {target} ×{amount}" if target and amount else f"Defeat {target}", tooltip_value("target", "Target"), "battle")
            handled.update({"amount", "target"})
        elif variant == "battle_critical_hits":
            amount = str(item.get("amount") or "").strip()
            add(f"Land {amount} critical hits", f"Critical hits: {amount}", "battle")
            handled.add("amount")
        elif variant == "damage_taken":
            amount = str(item.get("amount") or "").strip()
            add(f"Take {amount} damage", f"Damage taken: {amount}", "battle")
            handled.add("amount")
        elif variant == "recoil":
            amount = str(item.get("amount") or "").strip()
            add(f"Take {amount} recoil damage", f"Recoil damage: {amount}", "battle")
            handled.add("amount")
        elif variant == "stat_compare":
            high = _friendly_evolution_value(item.get("highStat"))
            low = _friendly_evolution_value(item.get("lowStat"))
            add(f"{high} > {low}" if high and low else "", "Stat comparison", "stat")
            handled.update({"highStat", "lowStat"})
        elif variant == "stat_equal":
            first = _friendly_evolution_value(item.get("statOne"))
            second = _friendly_evolution_value(item.get("statTwo"))
            add(f"{first} = {second}" if first and second else "", "Stats must be equal", "stat")
            handled.update({"statOne", "statTwo"})

        if item.get("requiredContext") and "requiredContext" not in handled:
            context = display_value("requiredContext")
            meta = item.get("__item_requiredContext")
            add(context, f"Use {context}" if meta else tooltip_value("requiredContext", "Item"), "item", meta)
            handled.add("requiredContext")
        if item.get("target") and "target" not in handled:
            target = _friendly_evolution_property(item.get("target"))
            add(target, tooltip_value("target", "Target"), "property")
            handled.add("target")

        for key, value in item.items():
            if key in handled or key.startswith("__") or value in (None, "", [], {}):
                continue
            label = _humanize_evolution_label(key)
            display = _friendly_evolution_value(value)
            add(f"{label}: {display}" if label else display, f"{key}: {value}", "condition")

    return chips


def _parse_spawn_condition_mapping(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _friendly_spawn_resource(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    token = text.lstrip("#")
    if ":" in token:
        token = token.split(":", 1)[1]
    token = token.rsplit("/", 1)[-1]
    token = re.sub(r"_anti$", "", token, flags=re.IGNORECASE)
    token = re.sub(r"^is_", "", token, flags=re.IGNORECASE)
    regional_suffixes = {
        "alolabiome": "alola",
        "galarbiome": "galar",
        "hisuibiome": "hisui",
        "johtobiome": "johto",
        "kalosbiome": "kalos",
        "kantobiome": "kanto",
        "sinnohbiome": "sinnoh",
        "unovabiome": "unova",
    }
    for suffix, replacement in regional_suffixes.items():
        if token.lower().endswith(suffix):
            token = token[: -len(suffix)].rstrip("_-") + f"_{replacement}"
            break
    return _humanize_evolution_label(token)


def _spawn_condition_chips(raw: Any, excluded: bool = False) -> List[Dict[str, Any]]:
    conditions = _parse_spawn_condition_mapping(raw)
    chips: List[Dict[str, Any]] = []
    seen: set[Tuple[str, str]] = set()
    handled: set[str] = set()

    def add(text: Any, tooltip: Any, kind: str = "condition", filter_args=None) -> None:
        display = str(text or "").strip()
        title = str(tooltip or "").strip()
        if not display:
            return
        token = (display.lower(), title.lower())
        if token in seen:
            return
        seen.add(token)
        chips.append(
            {
                "text": display,
                "tooltip": title,
                "kind": re.sub(r"[^a-z0-9-]", "", kind.lower()) or "condition",
                "excluded": "true" if excluded else "false",
                "filter_args": filter_args or {},
            }
        )

    def values_for(key: str) -> List[Any]:
        value = conditions.get(key)
        if isinstance(value, list):
            return value
        return [value] if value not in (None, "") else []

    def raw_tooltip(key: str, value: Any) -> str:
        rendered = json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else str(value)
        return f"{key}: {rendered}"

    for key, positive_prefix, excluded_prefix, kind in (
        ("biomes", "", "Not ", "biome"),
        ("biome", "", "Not ", "biome"),
        ("structures", "Near ", "Not near ", "structure"),
        ("dimensions", "", "Not ", "dimension"),
        ("neededBaseBlocks", "On ", "Not on ", "block"),
        ("neededNearbyBlocks", "Near ", "Not near ", "block"),
    ):
        values = values_for(key)
        if not values:
            continue
        prefix = excluded_prefix if excluded else positive_prefix
        for value in values:
            add(f"{prefix}{_friendly_spawn_resource(value)}", raw_tooltip(key, value), kind,
                sightings.condition_args(key, value))
        handled.add(key)

    def add_range(
        minimum_key: str,
        maximum_key: str,
        label: str,
        kind: str,
    ) -> None:
        minimum_value = conditions.get(minimum_key)
        maximum_value = conditions.get(maximum_key)
        minimum = "" if minimum_value in (None, "") else str(minimum_value).strip()
        maximum = "" if maximum_value in (None, "") else str(maximum_value).strip()
        if not minimum and not maximum:
            return
        if minimum and maximum:
            value = minimum if minimum == maximum else f"{minimum}–{maximum}"
        elif minimum:
            value = f"{minimum}+"
        else:
            value = f"up to {maximum}"
        display = f"{label} {value}"
        if excluded:
            display = f"Outside {display}" if minimum and maximum else f"Not {display}"
        add(display, f"{minimum_key}: {minimum or 'none'}; {maximum_key}: {maximum or 'none'}", kind,
            sightings.condition_args(minimum_key, condition=conditions))
        handled.update({minimum_key, maximum_key})

    add_range("minSkyLight", "maxSkyLight", "Sky light", "light")
    add_range("minLight", "maxLight", "Light", "light")
    add_range("minY", "maxY", "Y", "height")
    add_range("minX", "maxX", "X", "location")
    add_range("minLureLevel", "maxLureLevel", "Lure", "fishing")

    if conditions.get("bloodMoonOnly") is True:
        add("Blood moons only", "Only spawns during Fai's blood moon event", "time",
            sightings.condition_args("bloodMoonOnly", True))
        handled.add("bloodMoonOnly")
    if "minBloodMoonIntensity" in conditions:
        value = conditions["minBloodMoonIntensity"]
        try:
            display = f"Blood moon intensity ≥ {float(value) * 100:g}%"
        except (TypeError, ValueError):
            display = f"Minimum blood moon intensity: {value}"
        add(display, raw_tooltip("minBloodMoonIntensity", value), "phase")
        handled.add("minBloodMoonIntensity")

    habitat_phases = values_for("habitatPhases")
    if habitat_phases:
        for value in habitat_phases:
            display = f"Habitat phases {str(value).strip()}"
            if excluded:
                display = f"Not {display.lower()}"
            add(display, raw_tooltip("habitatPhases", value), "phase")
        handled.add("habitatPhases")

    for key, true_label, false_label, kind in (
        ("canSeeSky", "Open sky", "Sheltered", "sky"),
        ("isRaining", "Rain", "Clear weather", "weather"),
        ("isThundering", "Thunderstorm", "No thunder", "weather"),
        ("isSlimeChunk", "Slime chunk", "Not a slime chunk", "location"),
    ):
        if key not in conditions:
            continue
        label = true_label if bool(conditions.get(key)) else false_label
        if excluded:
            label = f"Not {label.lower()}"
        add(label, raw_tooltip(key, conditions.get(key)), kind,
            sightings.condition_args(key, conditions.get(key)))
        handled.add(key)

    for key, label, kind in (
        ("timeRange", "", "time"),
        ("moonPhase", "", "time"),
        ("lunarEvent", "", "time"),
        ("sereneSeasons", "", "season"),
        ("rodType", "Rod: ", "fishing"),
        ("bait", "Bait: ", "fishing"),
        ("presets", "Preset: ", "preset"),
    ):
        values = values_for(key)
        if not values:
            continue
        for value in values:
            moon_phases = ["Full moon", "Waning gibbous", "Last quarter", "Waning crescent",
                           "New moon", "Waxing crescent", "First quarter", "Waxing gibbous"]
            friendly = (moon_phases[int(value)] if key == "moonPhase" and str(value) in {str(i) for i in range(8)}
                        else _friendly_spawn_resource(value))
            if key == "timeRange":
                friendly = sightings.label("time", str(value))
            display = f"{label}{friendly}"
            if excluded:
                display = f"Not {display.lower()}"
            add(display, raw_tooltip(key, value), kind, sightings.condition_args(key, value))
        handled.add(key)

    for key, value in conditions.items():
        if key in handled or value in (None, "", [], {}):
            continue
        label = _humanize_evolution_label(key)
        if isinstance(value, list):
            rendered = ", ".join(_friendly_spawn_resource(item) for item in value)
        elif isinstance(value, dict):
            rendered = ", ".join(
                f"{_humanize_evolution_label(str(child_key))}: {_friendly_spawn_resource(child_value)}"
                for child_key, child_value in value.items()
            )
        else:
            rendered = _friendly_spawn_resource(value)
        display = f"{label}: {rendered}" if label else rendered
        if excluded:
            display = f"Not {display.lower()}"
        add(display, raw_tooltip(key, value), "condition", sightings.condition_args(key, value, conditions))

    return chips


def _format_spawn_range(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    match = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)\s*", text)
    if match:
        minimum = match.group(1).replace("-", "−")
        maximum = match.group(2).replace("-", "−")
        return f"{minimum}–{maximum}"
    return text.replace("-", "–")


def _spawn_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in {"true", "1", "yes", "on"}


def _format_spawn_properties(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""

    labels: List[str] = []
    for token in re.split(r"\s+", text):
        token = token.strip()
        if not token:
            continue
        if "=" in token:
            key, value = token.split("=", 1)
            key_label = _humanize_evolution_label(key)
            value_label = _friendly_spawn_resource(value)
            labels.append(f"{key_label}: {value_label}" if key_label else value_label)
            continue

        bias_match = re.fullmatch(r"(alola|galar|hisui|paldea|poukari)bias", token, flags=re.IGNORECASE)
        if bias_match:
            labels.append(f"{bias_match.group(1).capitalize()} bias")
        else:
            labels.append(_humanize_evolution_label(token))
    return "; ".join(label for label in labels if label)


def _decorate_herd_member(member: Dict[str, Any]) -> None:
    pokemon_query = str(member.get("pokemon") or "").strip()
    species_name = str(member.get("species_name") or "").strip()
    if not species_name:
        species_name = _humanize_evolution_label(str(member.get("species_id") or "").strip())
    if not species_name and pokemon_query:
        species_name = _humanize_evolution_label(pokemon_query.split(None, 1)[0].split(":")[-1])
    species_name = species_name or "Unknown Pokémon"

    form_name = str(member.get("form_name") or "Base").strip() or "Base"
    member["display_name"] = species_name if form_name.lower() == "base" else f"{species_name} ({form_name})"
    member["level_display"] = _format_spawn_range(member.get("level"))
    member["level_offset_display"] = _format_spawn_range(member.get("level_offset"))
    member["weight_display"] = str(member.get("weight") or "").strip()
    member["max_times_display"] = str(member.get("max_times") or "").strip()
    member["is_leader"] = _spawn_bool(member.get("is_leader"))
    member["is_follower"] = _spawn_bool(member.get("is_follower"))
    member["is_alpha"] = _spawn_bool(member.get("is_alpha")) or bool(
        re.search(r"(?:^|\s)alpha\s*=\s*true(?:\s|$)", pokemon_query, flags=re.IGNORECASE)
    )
    member["is_focus"] = _spawn_bool(member.get("is_focus"))

    role_chips: List[Dict[str, str]] = []
    if member["is_alpha"]:
        role_chips.append({"text": "Alpha", "kind": "alpha"})
    if member["is_leader"]:
        role_chips.append({"text": "Leader", "kind": "leader"})
    if member["is_follower"]:
        role_chips.append({"text": "Follower", "kind": "follower"})
    if not role_chips:
        role_chips.append({"text": "Member", "kind": "member"})
    if member["is_focus"]:
        role_chips.append({"text": "This entry", "kind": "focus"})
    member["role_chips"] = role_chips


def _decorate_spawn_entry(spawn: Dict[str, Any], index: int) -> None:
    spawn_id = str(spawn.get("spawn_id") or "").strip()
    spawn["display_name"] = _humanize_evolution_label(spawn_id) or f"Sighting {index}"
    context = str(spawn.get("context") or "").strip().lower()
    spawn["context_display"] = {
        "grounded": "On land",
        "fishing": "Fishing",
        "submerged": "Underwater",
        "surface": "Water surface",
        "seafloor": "Seafloor",
    }.get(context, _humanize_evolution_label(context) or "Any context")
    spawn["context_kind"] = re.sub(r"[^a-z0-9-]", "", context.replace("_", "-")) or "any"

    bucket = str(spawn.get("bucket") or "").strip().lower()
    bucket = "ultra-rare" if bucket == "ulra-rare" else bucket
    spawn["bucket_display"] = _humanize_evolution_label(bucket) or "Unspecified"
    spawn["bucket_kind"] = re.sub(r"[^a-z0-9-]", "", bucket) or "unspecified"
    raw_herd_members = spawn.get("herd_members")
    if isinstance(raw_herd_members, str):
        try:
            parsed_herd_members = json.loads(raw_herd_members)
        except Exception:
            parsed_herd_members = []
    else:
        parsed_herd_members = raw_herd_members
    herd_members = [dict(member) for member in parsed_herd_members or [] if isinstance(member, dict)]
    for member in herd_members:
        _decorate_herd_member(member)
    spawn["herd_members"] = herd_members

    spawn_kind = str(spawn.get("spawn_kind") or "").strip().lower()
    if spawn_kind not in {"standard", "herd", "alpha", "habitat", "blood-moon"}:
        spawn_type = str(spawn.get("type") or "").strip().lower()
        if spawn_type == "pokemon-blood-moon":
            spawn_kind = "blood-moon"
        elif spawn_type == "pokemon-habitat":
            spawn_kind = "habitat"
        elif any(member.get("is_alpha") for member in herd_members):
            spawn_kind = "alpha"
        elif herd_members or spawn_type == "pokemon-herd":
            spawn_kind = "herd"
        else:
            spawn_kind = "standard"
    spawn["spawn_kind"] = spawn_kind
    spawn["spawn_kind_display"] = {
        "standard": "Standard",
        "herd": "Herd",
        "alpha": "Alpha",
        "habitat": "Habitat",
        "blood-moon": "Blood Moon",
    }[spawn_kind]
    if spawn_kind == "standard":
        spawn["spawn_tab_kind"] = {
            "fishing": "fishing",
            "surface": "surface",
            "submerged": "underwater",
            "seafloor": "underwater",
        }.get(context, "standard")
    else:
        spawn["spawn_tab_kind"] = spawn_kind
    spawn["is_group_spawn"] = spawn_kind in {"herd", "alpha"}
    spawn["is_habitat_spawn"] = spawn_kind == "habitat"
    spawn["is_blood_moon_spawn"] = spawn_kind == "blood-moon"
    spawn["is_miniboss"] = _spawn_bool(spawn.get("is_miniboss"))
    if spawn["is_blood_moon_spawn"]:
        spawn["display_name"] = (
            str(spawn.get("miniboss_title") or "").strip() or "Blood Moon miniboss"
            if spawn["is_miniboss"] else "Blood Moon sighting"
        )
    pokemon_properties = str(spawn.get("pokemon") or "").split(maxsplit=1)
    spawn["blood_moon_properties_display"] = (
        _format_spawn_properties(pokemon_properties[1])
        if spawn["is_blood_moon_spawn"] and len(pokemon_properties) > 1 else ""
    )
    if spawn["is_habitat_spawn"]:
        habitat_name = str(spawn.get("habitat_name") or "").strip()
        if habitat_name:
            spawn["display_name"] = habitat_name
    spawn["habitat_id_display"] = str(spawn.get("habitat_id") or "").strip()
    spawn["habitat_type_display"] = _friendly_spawn_resource(spawn.get("habitat_type"))
    spawn["habitat_modifiers_display"] = _format_spawn_properties(spawn.get("habitat_modifiers"))
    spawn["max_herd_size_display"] = str(spawn.get("max_herd_size") or "").strip()
    spawn["level_display"] = _format_spawn_range(spawn.get("level"))
    spawn["weight_display"] = str(spawn.get("weight") or "").strip()

    preset_text = str(spawn.get("presets") or "").strip()
    spawn["preset_chips"] = [
        _humanize_evolution_label(value)
        for value in re.split(r"[;,]", preset_text)
        if value.strip()
    ]
    spawn["preset_filters"] = [
        {"text": _humanize_evolution_label(value), "value": value}
        for value in sightings.tokens(spawn.get("presets"))
    ]
    sightings.prepare_spawn(spawn)

    condition_mapping = _parse_spawn_condition_mapping(spawn.get("condition_json"))
    anticondition_mapping = _parse_spawn_condition_mapping(spawn.get("anticondition_json"))
    nested_conditions = condition_mapping.pop("condition", None)
    nested_anticonditions = condition_mapping.pop("anticondition", None)
    if isinstance(nested_conditions, dict):
        condition_mapping.update(nested_conditions)
    if isinstance(nested_anticonditions, dict):
        anticondition_mapping.update(nested_anticonditions)

    spawn["condition_chips"] = _spawn_condition_chips(condition_mapping, excluded=False)
    spawn["anticondition_chips"] = _spawn_condition_chips(anticondition_mapping, excluded=True)

    weight_multiplier_raw = spawn.get("weight_multiplier_json")
    if isinstance(weight_multiplier_raw, (dict, list)):
        weight_multiplier_payload = weight_multiplier_raw
    else:
        try:
            weight_multiplier_payload = json.loads(str(weight_multiplier_raw or "{}"))
        except Exception:
            weight_multiplier_payload = {}
    if isinstance(weight_multiplier_payload, dict):
        weight_multipliers = [weight_multiplier_payload] if weight_multiplier_payload else []
    elif isinstance(weight_multiplier_payload, list):
        weight_multipliers = [item for item in weight_multiplier_payload if isinstance(item, dict)]
    else:
        weight_multipliers = []

    spawn["weight_multiplier_chips"] = []
    for modifier in weight_multipliers:
        multiplier_raw = modifier.get("multiplier")
        multiplier_text = str(multiplier_raw or "").strip()
        try:
            multiplier_text = f"{float(multiplier_text):g}"
        except (TypeError, ValueError):
            pass
        if not multiplier_text:
            continue
        modifier_conditions = _spawn_condition_chips(modifier.get("condition"), excluded=False)
        modifier_anticonditions = _spawn_condition_chips(modifier.get("anticondition"), excluded=True)
        condition_text = " and ".join(
            chip["text"] for chip in modifier_conditions + modifier_anticonditions if chip.get("text")
        )
        display = f"Weight ×{multiplier_text}"
        if condition_text:
            display += f" during {condition_text}"
        spawn["weight_multiplier_chips"].append(
            {
                "text": display,
                "tooltip": "Conditional spawn-weight modifier",
            }
        )


def _entry_key(species_name: str, form_name: str) -> Tuple[str, str]:
    return (species_name.strip().lower(), form_name.strip().lower())


def _norm_form_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").strip().lower())


def _form_resolution_candidates(raw_form: str) -> List[str]:
    base = (raw_form or "").strip().lower()
    if not base:
        return ["base"]

    variants: List[str] = [base]
    normalized = re.sub(r"[\-_]+", " ", base).strip()
    if normalized and normalized not in variants:
        variants.append(normalized)

    tokens = [t for t in re.split(r"\s+", normalized) if t]
    if tokens:
        plain_parts: List[str] = []
        for token in tokens:
            if "=" in token:
                lhs, rhs = token.split("=", 1)
                lhs = lhs.strip()
                rhs = rhs.strip()
                if rhs:
                    plain_parts.append(rhs)
                    if "breed" in lhs:
                        plain_parts.extend([f"{rhs} breed", f"{rhs}-breed"])
            else:
                plain_parts.append(token)
        if plain_parts:
            plain = " ".join(plain_parts).strip()
            if plain and plain not in variants:
                variants.append(plain)

    dedup: List[str] = []
    seen: set[str] = set()
    for v in variants:
        key = _norm_form_key(v)
        if not key or key in seen:
            continue
        seen.add(key)
        dedup.append(v)

    # Regional adjective aliases frequently appear in evolution payloads.
    # Map them to the canonical short regional form tokens used by species rows.
    alias_map = {
        "alolan": "alola",
        "galarian": "galar",
        "hisuian": "hisui",
        "paldean": "paldea",
        "poukarian": "poukari",
    }
    expanded = list(dedup)
    for v in dedup:
        parts = [p for p in re.split(r"[\s\-]+", v.lower()) if p]
        if not parts:
            continue
        mapped_parts = [alias_map.get(p, p) for p in parts]
        mapped = " ".join(mapped_parts).strip()
        if mapped and mapped not in expanded:
            expanded.append(mapped)

    # Re-dedup with normalized keys.
    final: List[str] = []
    final_seen: set[str] = set()
    for v in expanded:
        key = _norm_form_key(v)
        if not key or key in final_seen:
            continue
        final_seen.add(key)
        final.append(v)
    return final


def _resolve_target_form_name(
    target_species: str,
    target_form: str,
    species_forms: Dict[str, List[Dict[str, Any]]],
) -> Tuple[str, str, bool]:
    def _compact(value: str) -> str:
        return re.sub(r"[^a-z0-9]", "", (value or "").lower())

    def _resolve_species_key(raw_species: str) -> str:
        raw = (raw_species or "").strip().lower()
        if not raw:
            return ""

        candidates: List[str] = []
        for value in [raw, raw.replace("_", " ").replace("-", " ")]:
            cleaned = " ".join(value.split()).strip()
            if cleaned and cleaned not in candidates:
                candidates.append(cleaned)
            no_paren = re.sub(r"\s*\([^)]*\)\s*$", "", cleaned).strip()
            if no_paren and no_paren not in candidates:
                candidates.append(no_paren)

        for cand in candidates:
            if cand in species_forms:
                return cand

        known_keys = list(species_forms.keys())
        for cand in candidates:
            for known in known_keys:
                if cand.startswith(f"{known} ") or cand.startswith(f"{known}("):
                    return known

        return ""

    species_key = _resolve_species_key(target_species)
    if not species_key:
        return (target_species, target_form, False)

    forms = species_forms[species_key]
    if not forms:
        return (target_species, target_form, False)

    canonical_species_name = forms[0].get("species_id", target_species) if forms else target_species

    by_key: Dict[str, str] = {_norm_form_key(f["form_name"]): f["form_name"] for f in forms}
    target_candidates = _form_resolution_candidates(target_form)
    if target_form.lower() in {"", "base"}:
        match = re.search(r"\(([^)]*)\)", (target_species or ""))
        if match:
            for candidate in _form_resolution_candidates(match.group(1)):
                if candidate not in target_candidates:
                    target_candidates.append(candidate)
    if target_candidates == ["base"]:
        default_form = min(forms, key=_form_selection_order)
        return (canonical_species_name, default_form["form_name"], True)

    for candidate in target_candidates:
        found = by_key.get(_norm_form_key(candidate))
        if found:
            return (canonical_species_name, found, True)

    for form in forms:
        aliases = {_norm_form_key(alias) for alias in form.get("form_aliases", [])}
        if any(_norm_form_key(candidate) in aliases for candidate in target_candidates):
            return (canonical_species_name, form["form_name"], True)

    raw_target_form = (target_form or "").strip().lower()
    has_key_value_form = (
        "=" in raw_target_form
        or any("=" in c for c in target_candidates)
        or "=" in (target_species or "")
    )

    # Gendered evolutions often use "Male" while dataset rows keep male as "Base".
    # If no explicit male form exists, resolve male-targeted links to Base.
    target_candidate_keys = {_norm_form_key(c) for c in target_candidates}
    base_form = by_key.get("base")
    if base_form and target_candidate_keys.intersection({"male", "m"}):
        if "male" not in by_key and "m" not in by_key:
            return (canonical_species_name, base_form, True)

    # Fuzzy fallback: choose best token overlap among known forms.
    candidate_tokens: set[str] = set()
    for candidate in target_candidates:
        candidate_tokens.update(t for t in re.split(r"[^a-z0-9]+", candidate.lower()) if t)
    if candidate_tokens:
        best_form = ""
        best_score = 0
        tie = False
        for form in forms:
            form_name = form["form_name"]
            form_tokens = {t for t in re.split(r"[^a-z0-9]+", form_name.lower()) if t}
            score = len(candidate_tokens & form_tokens)
            if score > best_score:
                best_form = form_name
                best_score = score
                tie = False
            elif score == best_score and score > 0:
                tie = True
        if best_score > 0 and not tie:
            return (canonical_species_name, best_form, True)

    # Some evolution payloads encode form as key=value tokens (e.g. "stance_forme=shield")
    # while the dataset merges that state into Base. If unresolved and Base exists, use Base.
    if base_form and has_key_value_form:
        return (canonical_species_name, base_form, True)

    return (canonical_species_name, target_form, False)


def _image_token(value: str) -> str:
    text = (value or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "", text)
    return text


def _name_variants(value: str) -> List[str]:
    raw = strip_resource_namespace(value).lower()
    raw = raw.replace("/", " ")
    tokens = [t for t in re.split(r"[^a-z0-9]+", raw) if t]
    if not tokens:
        return []
    spaced = " ".join(tokens)
    variants = [
        spaced,
        spaced.replace(" ", "_"),
        spaced.replace(" ", "-"),
        "".join(tokens),
    ]
    dedup: List[str] = []
    seen: set[str] = set()
    for item in variants:
        if item and item not in seen:
            seen.add(item)
            dedup.append(item)
    return dedup


_FORM_TOKEN_CANON = {
    "alolan": "alola",
    "galarian": "galar",
    "hisuian": "hisui",
    "paldean": "paldea",
    "poukarian": "poukari",
    "sanrosan": "sanrosa",
    "female": "female",
    "f": "female",
    "male": "male",
    "m": "male",
    "captain": "cap",
}

_FORM_TOKEN_EXPANSIONS = {
    "alola": {"alola", "alolan", "alola_bias", "alolan_bias"},
    "galar": {"galar", "galarian", "galar_bias", "galarian_bias"},
    "hisui": {"hisui", "hisuian", "hisui_bias", "hisuian_bias"},
    "paldea": {"paldea", "paldean", "paldea_bias", "paldean_bias"},
    "poukari": {"poukari", "poukarian"},
    "sanrosa": {"sanrosa", "sanrosan"},
    "female": {"female", "f"},
    "male": {"male", "m"},
    "cap": {"cap", "captain"},
}

_GENERIC_FORM_TOKENS = {"base", "default", "normal", "form", "male", "female", "mega", "gmax"}


def _canonical_form_tokens(text: str) -> set[str]:
    out: set[str] = set()
    for token in re.split(r"[^a-z0-9]+", (text or "").lower()):
        if not token:
            continue
        out.add(_FORM_TOKEN_CANON.get(token, token))
    return out


def _expand_form_variants(value: str, alias_values: List[str] | None = None) -> List[str]:
    base = _name_variants(value)
    main_tokens = [t for t in re.split(r"[^a-z0-9]+", " ".join(base).lower()) if t]
    modifiers = [m for m in ["mega", "gmax", "male", "female"] if m in main_tokens]

    for alias in alias_values or []:
        alias_variants = _name_variants(alias)
        base.extend(alias_variants)
        for alias_variant in alias_variants:
            alias_tokens = [t for t in re.split(r"[^a-z0-9]+", alias_variant.lower()) if t]
            if not alias_tokens:
                continue
            for modifier in modifiers:
                if modifier in alias_tokens:
                    continue
                base.append(f"{alias_variant} {modifier}")
                base.append(f"{modifier} {alias_variant}")
    expanded: set[str] = set(base)
    for variant in base:
        tokens = [t for t in re.split(r"[^a-z0-9]+", variant.lower()) if t]
        if not tokens:
            continue
        token_options: List[List[str]] = []
        for token in tokens:
            canon = _FORM_TOKEN_CANON.get(token, token)
            opts = list(_FORM_TOKEN_EXPANSIONS.get(canon, {token}))
            if token not in opts:
                opts.append(token)
            token_options.append(opts)
        combos = {" ".join(combo) for combo in product(*token_options)}
        for combo in combos:
            expanded.add(combo)
            expanded.add(combo.replace(" ", "_"))
            expanded.add(combo.replace(" ", "-"))
            expanded.add(combo.replace(" ", ""))
    values = [x for x in expanded if x]
    values.sort(
        key=lambda v: (
            -len([t for t in re.split(r"[^a-z0-9]+", v.lower()) if t]),
            -len(v),
            v,
        )
    )
    return values


def _static_url(path: Path, root_dir: Path, url_root: str) -> str:
    rel = path.relative_to(root_dir).as_posix()
    return f"{url_root}/{quote(rel, safe='/')}"


def _ext_cache_key(exts: List[str]) -> Tuple[str, ...]:
    return tuple(sorted({ext.lower() for ext in exts if ext}))


def _cached_child_dirs(path: Path) -> List[Path]:
    key = str(path)
    cached = _ASSET_CHILD_DIRS_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        children = [child for child in path.iterdir() if child.is_dir()]
    except Exception:
        children = []
    _ASSET_CHILD_DIRS_CACHE[key] = children
    return children


def _excluded_dir_key(excluded_top_level_dirs: set[str] | None) -> Tuple[str, ...]:
    return tuple(sorted({name.strip().lower() for name in excluded_top_level_dirs or set() if name.strip()}))


def _asset_child_dirs(
    root_dir: Path,
    parent_dir: Path,
    excluded_top_level_dirs: set[str] | None,
) -> List[Path]:
    children = _cached_child_dirs(parent_dir)
    if parent_dir != root_dir or not excluded_top_level_dirs:
        return children
    excluded = set(_excluded_dir_key(excluded_top_level_dirs))
    return [child for child in children if child.name.lower() not in excluded]


def _cached_group_dirs(root_dir: Path, excluded_top_level_dirs: set[str] | None = None) -> List[Path]:
    key = (str(root_dir), _excluded_dir_key(excluded_top_level_dirs))
    cached = _ASSET_GROUP_DIRS_CACHE.get(key)
    if cached is not None:
        return cached
    groups = [root_dir] + _asset_child_dirs(root_dir, root_dir, excluded_top_level_dirs)
    _ASSET_GROUP_DIRS_CACHE[key] = groups
    return groups


def _cached_species_dirs_by_token(
    root_dir: Path,
    excluded_top_level_dirs: set[str] | None = None,
) -> Dict[str, List[Path]]:
    key = (str(root_dir), _excluded_dir_key(excluded_top_level_dirs))
    cached = _ASSET_SPECIES_DIR_TOKEN_CACHE.get(key)
    if cached is not None:
        return cached

    by_token: Dict[str, List[Path]] = defaultdict(list)
    for group_dir in _cached_group_dirs(root_dir, excluded_top_level_dirs):
        for child_dir in _asset_child_dirs(root_dir, group_dir, excluded_top_level_dirs):
            token = _image_token(child_dir.name)
            if token:
                by_token[token].append(child_dir)
    result = {token: paths for token, paths in by_token.items()}
    _ASSET_SPECIES_DIR_TOKEN_CACHE[key] = result
    return result


def _cached_dir_files_with_ext(path: Path, exts: List[str]) -> List[Path]:
    ext_key = _ext_cache_key(exts)
    key = (str(path), ext_key)
    cached = _ASSET_DIR_FILES_CACHE.get(key)
    if cached is not None:
        return cached
    ext_set = set(ext_key)
    try:
        files = [child for child in path.iterdir() if child.is_file() and child.suffix.lower() in ext_set]
    except Exception:
        files = []
    _ASSET_DIR_FILES_CACHE[key] = files
    return files


def _cached_nested_assets(
    species_dir: Path,
    exts: List[str],
) -> Tuple[Dict[Tuple[str, str], Path], List[Path]]:
    ext_key = _ext_cache_key(exts)
    key = (str(species_dir), ext_key)
    cached = _ASSET_NESTED_CACHE.get(key)
    if cached is not None:
        return cached

    ext_set = set(ext_key)
    nested_assets_by_stem: Dict[Tuple[str, str], Path] = {}
    nested_assets: List[Path] = []
    try:
        walker = species_dir.rglob("*")
    except Exception:
        walker = []
    for nested_path in walker:
        if not nested_path.is_file():
            continue
        nested_ext = nested_path.suffix.lower()
        if nested_ext not in ext_set:
            continue
        nested_assets.append(nested_path)
        nested_key = (nested_path.stem.lower(), nested_ext)
        existing = nested_assets_by_stem.get(nested_key)
        if existing is None or len(nested_path.parts) < len(existing.parts):
            nested_assets_by_stem[nested_key] = nested_path

    cached_value = (nested_assets_by_stem, nested_assets)
    _ASSET_NESTED_CACHE[key] = cached_value
    return cached_value


def _cached_shallow_assets(
    root_dir: Path,
    exts: List[str],
    excluded_top_level_dirs: set[str] | None = None,
) -> Tuple[Dict[Tuple[str, str], Path], List[Path]]:
    ext_key = _ext_cache_key(exts)
    key = (str(root_dir), ext_key, _excluded_dir_key(excluded_top_level_dirs))
    cached = _ASSET_SHALLOW_FILE_CACHE.get(key)
    if cached is not None:
        return cached

    by_stem: Dict[Tuple[str, str], Path] = {}
    assets: List[Path] = []
    for group_dir in _cached_group_dirs(root_dir, excluded_top_level_dirs):
        for asset_path in _cached_dir_files_with_ext(group_dir, exts):
            assets.append(asset_path)
            pair = (asset_path.stem.lower(), asset_path.suffix.lower())
            existing = by_stem.get(pair)
            if existing is None or len(asset_path.parts) < len(existing.parts):
                by_stem[pair] = asset_path
        for child_dir in _asset_child_dirs(root_dir, group_dir, excluded_top_level_dirs):
            for asset_path in _cached_dir_files_with_ext(child_dir, exts):
                assets.append(asset_path)
                pair = (asset_path.stem.lower(), asset_path.suffix.lower())
                existing = by_stem.get(pair)
                if existing is None or len(asset_path.parts) < len(existing.parts):
                    by_stem[pair] = asset_path

    cached_value = (by_stem, assets)
    _ASSET_SHALLOW_FILE_CACHE[key] = cached_value
    return cached_value


def _resolve_local_asset_url(
    species_name: str,
    form_name: str,
    form_aliases: List[str] | None,
    roots: List[Tuple[Path, str]],
    exts: List[str],
    fallback_url: str,
    allow_base_fallback: bool = True,
    excluded_top_level_dirs: set[str] | None = None,
) -> str:
    species_token = _image_token(species_name)
    form_token = _image_token(form_name)
    if not species_token:
        return fallback_url

    species_variants = _name_variants(species_name)
    form_variants = _expand_form_variants(form_name, form_aliases)

    for root_dir, url_root in roots:
        if not root_dir.exists():
            continue

        group_dirs = _cached_group_dirs(root_dir, excluded_top_level_dirs)
        shallow_by_stem, shallow_assets = _cached_shallow_assets(root_dir, exts, excluded_top_level_dirs)

        flat_form_stems: List[str] = []
        has_flat_form_match = False
        if form_token not in {"", "base"}:
            for base in species_variants:
                for f in form_variants:
                    flat_form_stems.append(f"{base}_{f}")
                    flat_form_stems.append(f"{base}-{f}")
                    flat_form_stems.append(f"{f}_{base}")
                    flat_form_stems.append(f"{f}-{base}")
                    form_parts = [p for p in re.split(r"[_\-]+", f.lower()) if p]
                    if len(form_parts) > 1:
                        prefix = form_parts[0]
                        suffix_us = "_".join(form_parts[1:])
                        suffix_hy = "-".join(form_parts[1:])
                        flat_form_stems.append(f"{prefix}_{base}_{suffix_us}")
                        flat_form_stems.append(f"{prefix}-{base}-{suffix_hy}")
                    flat_form_stems.append(f"{base}_{f}_male")
                    flat_form_stems.append(f"{base}_{f}_female")

            seen_probe: set[str] = set()
            for stem in flat_form_stems:
                if not stem or stem in seen_probe:
                    continue
                seen_probe.add(stem)
                for ext in exts:
                    if (stem.lower(), ext.lower()) in shallow_by_stem:
                        has_flat_form_match = True
                        break
                if has_flat_form_match:
                    break

            if not has_flat_form_match:
                wanted = _canonical_form_tokens(" ".join(form_variants))
                wanted_specific = wanted - _GENERIC_FORM_TOKENS
                species_token_union: set[str] = set()
                for value in species_variants:
                    if value:
                        species_token_union.update(_canonical_form_tokens(value))

                if wanted_specific and species_token_union:
                    for asset_path in shallow_assets:
                        stem_tokens = _canonical_form_tokens(asset_path.stem)
                        if not stem_tokens:
                            continue
                        if not (stem_tokens & species_token_union):
                            continue
                        if len(stem_tokens & wanted_specific) > 0:
                            has_flat_form_match = True
                            break

        form_species_dirs: List[Path] = []
        base_species_dirs: List[Path] = []
        seen_species_dirs: set[Path] = set()

        def _add_species_dir(bucket: List[Path], path: Path) -> None:
            if path.is_dir() and path not in seen_species_dirs:
                seen_species_dirs.add(path)
                bucket.append(path)

        combined_dir_candidates: List[str] = []
        if form_token not in {"", "base"}:
            for base in species_variants:
                for f in form_variants:
                    combined_dir_candidates.extend(
                        [
                            f"{base}_{f}",
                            f"{base}-{f}",
                            f"{base}{f}",
                            f"{f}_{base}",
                            f"{f}-{base}",
                            f"{f}{base}",
                        ]
                    )

        species_dirs_by_token = _cached_species_dirs_by_token(root_dir, excluded_top_level_dirs)
        combined_dir_tokens = {_image_token(v) for v in combined_dir_candidates if v}
        exact_species_tokens = {_image_token(v) for v in species_variants if v}

        for token in combined_dir_tokens:
            if not token:
                continue
            for path in species_dirs_by_token.get(token, []):
                _add_species_dir(form_species_dirs, path)
        for token in exact_species_tokens:
            if not token:
                continue
            for path in species_dirs_by_token.get(token, []):
                _add_species_dir(base_species_dirs, path)

        species_dirs: List[Path] = form_species_dirs + base_species_dirs

        if not species_dirs:
            # Fallback to direct path checks for unusual structures that don't
            # follow the indexed group/species directory layout.
            form_scan_hits: List[Path] = []
            base_scan_hits: List[Path] = []
            for group_dir in group_dirs:
                for candidate in combined_dir_candidates:
                    _add_species_dir(form_scan_hits, group_dir / candidate)
                for candidate in species_variants:
                    _add_species_dir(base_scan_hits, group_dir / candidate)
            species_dirs = form_scan_hits + base_scan_hits

        for species_dir in species_dirs:
            base_name_variants = _name_variants(species_dir.name) + species_variants
            base_stems: List[str] = []
            seen_stems: set[str] = set()
            for stem in base_name_variants:
                if stem and stem not in seen_stems:
                    seen_stems.add(stem)
                    base_stems.append(stem)

            has_nested_dirs = len(_cached_child_dirs(species_dir)) > 0
            nested_assets_by_stem: Dict[Tuple[str, str], Path] | None = None
            nested_assets: List[Path] | None = None

            stem_candidates: List[str] = []
            if form_token in {"", "base"}:
                stem_candidates.extend(base_stems)
                stem_candidates.extend(f"{base}_base" for base in base_stems)
                stem_candidates.extend(f"{base}_male" for base in base_stems)
                stem_candidates.extend(f"{base}_female" for base in base_stems)
            else:
                for base in base_stems:
                    for f in form_variants:
                        stem_candidates.append(f"{base}_{f}")
                        stem_candidates.append(f"{base}-{f}")
                        stem_candidates.append(f"{f}_{base}")
                        stem_candidates.append(f"{f}-{base}")
                        form_parts = [p for p in re.split(r"[_\-]+", f.lower()) if p]
                        if len(form_parts) > 1:
                            prefix = form_parts[0]
                            suffix_us = "_".join(form_parts[1:])
                            suffix_hy = "-".join(form_parts[1:])
                            stem_candidates.append(f"{prefix}_{base}_{suffix_us}")
                            stem_candidates.append(f"{prefix}-{base}-{suffix_hy}")
                        stem_candidates.append(f"{base}_{f}_male")
                        stem_candidates.append(f"{base}_{f}_female")

            checked: set[str] = set()
            for stem in stem_candidates:
                if not stem or stem in checked:
                    continue
                checked.add(stem)
                for ext in exts:
                    asset_path = species_dir / f"{stem}{ext}"
                    if asset_path.exists():
                        return _static_url(asset_path, root_dir, url_root)
                    if has_nested_dirs:
                        if nested_assets_by_stem is None:
                            nested_assets_by_stem, nested_assets = _cached_nested_assets(species_dir, exts)
                        nested_match = nested_assets_by_stem.get((stem.lower(), ext.lower()))
                        if nested_match is not None:
                            return _static_url(nested_match, root_dir, url_root)

            # Fuzzy fallback: if direct form naming fails, try best suffix token match
            # among species files (useful when models use aspect-like suffixes).
            if form_token not in {"", "base"} and not has_flat_form_match:
                wanted = _canonical_form_tokens(" ".join(form_variants))
                wanted_specific = wanted - _GENERIC_FORM_TOKENS
                if not wanted_specific:
                    wanted = set()
                best_score = 0
                best_path: Path | None = None
                if wanted and has_nested_dirs:
                    if nested_assets_by_stem is None or nested_assets is None:
                        nested_assets_by_stem, nested_assets = _cached_nested_assets(species_dir, exts)
                    for asset_path in nested_assets:
                        stem = asset_path.stem.lower()
                        suffix = ""
                        for base in base_stems:
                            if stem.startswith(f"{base}_"):
                                suffix = stem[len(base) + 1 :]
                                break
                            if stem.startswith(f"{base}-"):
                                suffix = stem[len(base) + 1 :]
                                break
                        if not suffix:
                            continue
                        suffix_tokens = _canonical_form_tokens(suffix)
                        specific_score = len(wanted_specific & suffix_tokens)
                        if specific_score <= 0:
                            continue
                        score = len(wanted & suffix_tokens)
                        if score > best_score:
                            best_score = score
                            best_path = asset_path
                    if best_path is not None and best_score > 0:
                        return _static_url(best_path, root_dir, url_root)

        # For non-base forms, only fall back to base assets after all species dirs
        # failed to match a form-specific model and no flat form file exists.
        if allow_base_fallback and form_token not in {"", "base"} and not has_flat_form_match:
            for species_dir in species_dirs:
                base_name_variants = _name_variants(species_dir.name) + species_variants
                base_stems: List[str] = []
                seen_stems: set[str] = set()
                for stem in base_name_variants:
                    if stem and stem not in seen_stems:
                        seen_stems.add(stem)
                        base_stems.append(stem)

                has_nested_dirs = len(_cached_child_dirs(species_dir)) > 0
                nested_assets_by_stem: Dict[Tuple[str, str], Path] | None = None

                fallback_stems: List[str] = []
                fallback_stems.extend(base_stems)
                fallback_stems.extend(f"{base}_male" for base in base_stems)
                fallback_stems.extend(f"{base}_female" for base in base_stems)

                checked_fallback: set[str] = set()
                for stem in fallback_stems:
                    if not stem or stem in checked_fallback:
                        continue
                    checked_fallback.add(stem)
                    for ext in exts:
                        asset_path = species_dir / f"{stem}{ext}"
                        if asset_path.exists():
                            return _static_url(asset_path, root_dir, url_root)
                        if has_nested_dirs:
                            if nested_assets_by_stem is None:
                                nested_assets_by_stem, _ = _cached_nested_assets(species_dir, exts)
                            nested_match = nested_assets_by_stem.get((stem.lower(), ext.lower()))
                            if nested_match is not None:
                                return _static_url(nested_match, root_dir, url_root)

        # Backward-compatible flat-file fallback at root/group level.
        flat_stems: List[str] = []
        if form_token in {"", "base"}:
            flat_stems.extend(species_variants)
            flat_stems.extend(f"{base}_base" for base in species_variants)
            flat_stems.extend(f"{base}_male" for base in species_variants)
            flat_stems.extend(f"{base}_female" for base in species_variants)
        else:
            for base in species_variants:
                for f in form_variants:
                    flat_stems.append(f"{base}_{f}")
                    flat_stems.append(f"{base}-{f}")
                    flat_stems.append(f"{f}_{base}")
                    flat_stems.append(f"{f}-{base}")
                    form_parts = [p for p in re.split(r"[_\-]+", f.lower()) if p]
                    if len(form_parts) > 1:
                        prefix = form_parts[0]
                        suffix_us = "_".join(form_parts[1:])
                        suffix_hy = "-".join(form_parts[1:])
                        flat_stems.append(f"{prefix}_{base}_{suffix_us}")
                        flat_stems.append(f"{prefix}-{base}-{suffix_hy}")
                    flat_stems.append(f"{base}_{f}_male")
                    flat_stems.append(f"{base}_{f}_female")
            if allow_base_fallback:
                flat_stems.extend(species_variants)
                flat_stems.extend(f"{base}_male" for base in species_variants)
                flat_stems.extend(f"{base}_female" for base in species_variants)

        seen_flat: set[str] = set()
        for stem in flat_stems:
            if not stem or stem in seen_flat:
                continue
            seen_flat.add(stem)
            for ext in exts:
                matched = shallow_by_stem.get((stem.lower(), ext.lower()))
                if matched is not None:
                    return _static_url(matched, root_dir, url_root)

        # Fuzzy fallback for flat file packs where form token order differs
        # (e.g. golurk_copper_mega_weathered vs form "Mega Weathered Copper").
        if form_token not in {"", "base"}:
            wanted = _canonical_form_tokens(" ".join(form_variants))
            wanted_specific = wanted - _GENERIC_FORM_TOKENS
            if wanted_specific:
                species_token_union: set[str] = set()
                for value in species_variants:
                    if value:
                        species_token_union.update(_canonical_form_tokens(value))

                best_score = 0
                best_path: Path | None = None
                for asset_path in shallow_assets:
                    stem_tokens = _canonical_form_tokens(asset_path.stem)
                    if not stem_tokens:
                        continue
                    if species_token_union and not (stem_tokens & species_token_union):
                        continue
                    specific_score = len(stem_tokens & wanted_specific)
                    if specific_score <= 0:
                        continue
                    score = len(stem_tokens & wanted)
                    if score > best_score:
                        best_score = score
                        best_path = asset_path
                if best_path is not None and best_score > 0:
                    return _static_url(best_path, root_dir, url_root)

    return fallback_url


def _resolve_local_image_url(species_name: str, form_name: str, allow_base_fallback: bool = True) -> str:
    return _resolve_local_asset_url(
        species_name=species_name,
        form_name=form_name,
        form_aliases=None,
        roots=[(STATIC_IMAGES_DIR, "/static/images")],
        exts=[".png", ".gif", ".webp", ".jpg", ".jpeg"],
        fallback_url="/static/images/fallback.png",
        allow_base_fallback=allow_base_fallback,
        excluded_top_level_dirs=POKEMON_IMAGE_EXCLUDED_DIRS,
    )


def _resolve_local_model_url(
    species_name: str,
    form_name: str,
    form_aliases: List[str] | None = None,
    allow_base_fallback: bool = True,
) -> str:
    return _resolve_local_asset_url(
        species_name=species_name,
        form_name=form_name,
        form_aliases=form_aliases,
        roots=[(STATIC_MODELS_DIR, "/static/models")],
        exts=[".glb", ".gltf", ".glft"],
        fallback_url="",
        allow_base_fallback=allow_base_fallback,
    )


def _to_int(value: Any) -> int:
    try:
        return int(str(value).strip())
    except Exception:
        return 0


def _stat_color(value: int) -> str:
    # Keep low stats red through 30; 200+ stats use a bright cyan blue.
    stops = ((1, 232, 48, 48), (30, 232, 48, 48), (90, 221, 221, 60),
             (120, 142, 217, 38), (150, 34, 195, 34), (200, 69, 205, 255))
    value = max(1, value)
    for lower, upper in zip(stops, stops[1:]):
        if value <= upper[0]:
            fraction = (value - lower[0]) / (upper[0] - lower[0])
            color = tuple(round(start + (end - start) * fraction)
                          for start, end in zip(lower[1:], upper[1:]))
            return f'rgb({color[0]} {color[1]} {color[2]})'
    return f'rgb({stops[-1][1]} {stops[-1][2]} {stops[-1][3]})'


def _build_stat_rows(row: Dict[str, str]) -> Tuple[List[Dict[str, Any]], int]:
    stats = [
        ("HP", row.get("stat_hp")),
        ("Attack", row.get("stat_attack")),
        ("Defense", row.get("stat_defense")),
        ("Sp. Attack", row.get("stat_special_attack")),
        ("Sp. Defense", row.get("stat_special_defense")),
        ("Speed", row.get("stat_speed")),
    ]
    stat_rows: List[Dict[str, Any]] = []
    total = 0
    for name, raw in stats:
        value = _to_int(raw)
        total += value
        percent = max(0, min(100, int((value / 255) * 100))) if value > 0 else 0
        stat_rows.append(
            {
                "name": name,
                "value": value,
                "percent": percent,
                "color": _stat_color(value),
            }
        )
    return stat_rows, total


def _get_species_groups(entries: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        groups[entry["species_slug"]].append(entry)
    for species_slug in groups:
        groups[species_slug].sort(key=_form_selection_order)
    return groups


def _form_selection_order(entry: Dict[str, Any]) -> tuple:
    return (0 if entry.get("form_is_default") else 1,
            entry.get("form_order", 0 if entry["form_name"].lower() == "base" else 1),
            entry["form_name"].lower())


def _disambiguate_route_slugs(entries: List[Dict[str, Any]]) -> None:
    """Keep readable display-name routes unless multiple species share one slug."""
    species_by_slug: Dict[str, set[str]] = defaultdict(set)
    for entry in entries:
        species_id = str(entry.get("species_id") or entry.get("species_name") or "").strip().lower()
        species_by_slug[str(entry.get("species_slug") or "")].add(species_id)

    reserved_slugs = {slug for slug, species_ids in species_by_slug.items() if len(species_ids) == 1}
    replacement_by_species: Dict[Tuple[str, str], str] = {}
    for shared_slug, species_ids in sorted(species_by_slug.items()):
        if len(species_ids) <= 1:
            continue
        for species_id in sorted(species_ids):
            base_slug = slugify(species_id) or shared_slug or "species"
            candidate = base_slug
            suffix = 2
            while candidate in reserved_slugs:
                candidate = f"{base_slug}-{suffix}"
                suffix += 1
            reserved_slugs.add(candidate)
            replacement_by_species[(shared_slug, species_id)] = candidate

    if not replacement_by_species:
        return

    for entry in entries:
        old_species_slug = str(entry.get("species_slug") or "")
        species_id = str(entry.get("species_id") or entry.get("species_name") or "").strip().lower()
        replacement = replacement_by_species.get((old_species_slug, species_id))
        if not replacement:
            continue
        entry["species_slug"] = replacement
        entry["entry_slug"] = _entry_route_slug(replacement, entry["form_slug"])


def _attach_spawn_member_links(entries: List[Dict[str, Any]]) -> None:
    entry_index = {
        _entry_key(entry.get("species_id", entry["species_name"]), entry["form_name"]): entry
        for entry in entries
    }
    species_forms: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        species_id = str(entry.get("species_id") or entry.get("species_name") or "").strip().lower()
        if species_id:
            species_forms[species_id].append(entry)

    for entry in entries:
        for spawn in entry.get("spawn_entries", []):
            for member in spawn.get("herd_members", []):
                member["target_exists"] = False
                member["target_species_slug"] = ""
                member["target_form_slug"] = ""
                member["target_form_is_base"] = True
                if member.get("is_focus"):
                    continue

                target_species_id = str(member.get("species_id") or "").strip()
                target_form = str(member.get("form_name") or "Base").strip() or "Base"
                if not target_species_id:
                    continue

                resolved_species_id, resolved_form, resolved = _resolve_target_form_name(
                    target_species_id,
                    target_form,
                    species_forms,
                )
                if not resolved:
                    continue
                target = entry_index.get(_entry_key(resolved_species_id, resolved_form))
                if not target:
                    continue

                canonical_form = str(target.get("form_name") or "Base").strip() or "Base"
                target_species_name = str(
                    target.get("species_display_name") or target.get("species_name") or member.get("species_name") or ""
                ).strip()
                member["display_name"] = (
                    target_species_name
                    if canonical_form.lower() == "base"
                    else f"{target_species_name} ({canonical_form})"
                )
                member["target_exists"] = True
                member["target_species_slug"] = target["species_slug"]
                member["target_form_slug"] = target["form_slug"]
                member["target_form_is_base"] = canonical_form.lower() == "base"


def _base_species_entries(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    groups = _get_species_groups(entries)
    base_list: List[Dict[str, Any]] = []
    for species_slug in sorted(groups.keys()):
        forms = groups[species_slug]
        base_list.append(forms[0])
    return base_list


def _attach_interaction_links(entries: List[Dict[str, Any]]) -> None:
    # Generator outcomes already contain canonical IDs and form names. Resolve
    # exactly, after route disambiguation; a missing form must never link to Base.
    targets = {_entry_key(e["species_id"], e["form_name"]): e for e in entries}
    for entry in entries:
        visible = []
        for interaction in entry.get("interactions", []):
            outputs = []
            for output in interaction.get("outputs", []):
                if output.get("kind") == "pokemon":
                    target = targets.get(_entry_key(output.get("species_id", ""), output.get("form_name", "")))
                    if not target:
                        continue
                    output.update(species_slug=target["species_slug"], form_slug=target["form_slug"],
                                  display_name=target["species_display_name"] + target["form_display_suffix"])
                    output["form_entry"] = {key: target[key] for key in (
                        "species_slug", "species_display_name", "form_slug", "form_name",
                        "form_is_base", "dex_number", "type_1_meta", "type_2_meta",
                    )}
                outputs.append(output)
            if outputs:
                interaction["outputs"] = outputs
                visible.append(interaction)
        entry["interactions"] = visible


class _RowLookup(dict):
    def __init__(self, values):
        super().__init__(values)
        self.compact_values = {re.sub(r"[^a-z0-9]", "", str(key or "").lower()): value
                               for key, value in self.items()}


def normalize_row(
    row: Dict[str, str],
    move_index: Dict[str, Dict[str, str]],
    ability_index: Dict[str, Dict[str, str]],
    *, prepare_search: bool = True, shared_moves: bool = False,
) -> Dict[str, Any]:
    row = _RowLookup(row)
    species = (row.get("species_name") or "").strip()
    species_id = (row.get("species_id") or _norm_lookup_id(species)).strip()
    form = (row.get("form_name") or "").strip() or "Base"
    form_is_base = form.lower() == "base"
    form_display_suffix = "" if form_is_base else f" ({form})"
    species_display_name = (row.get("species_display_name") or species).strip() or species
    # IDs survive addon translations and renames, keeping open URLs valid
    # when the addon providing a display name is disabled.
    species_slug = slugify(species_id)
    form_slug = _form_route_slug(form)
    entry_slug = _entry_route_slug(species_slug, form_slug)
    form_aliases = _parse_json_string_list((row.get("form_aliases_json") or "").strip())

    evolutions = []
    for evo in _parse_json_list((row.get("evolutions_json") or "").strip()):
        target_species = (evo.get("target_species_name") or "").strip()
        target_species_id = (evo.get("target_species_id") or _norm_lookup_id(target_species)).strip()
        target_form = (evo.get("target_form_name") or "").strip() or "Base"
        method = (evo.get("method") or "").strip()
        evolution_id = (evo.get("evolution_id") or evo.get("id") or "").strip()
        requirements = with_blood_stone_event_requirement(evo.get("requirements"))
        requirements_display = _format_evolution_requirements(requirements)
        requirements_compact = _compact_evolution_requirements(requirements, move_index)
        method_meta = _evolution_method_meta(method)
        target_species_slug = slugify(target_species)
        target_form_slug = _form_route_slug(target_form)
        target_slug = _entry_route_slug(target_species_slug, target_form_slug) if target_species else ""
        evolutions.append(
            {
                "evolution_id": evolution_id,
                "target_species_id": target_species_id,
                "target_species_name": target_species,
                "target_form_name": target_form,
                "target_species_slug": target_species_slug,
                "target_form_slug": target_form_slug,
                "target_slug": target_slug,
                "method": method,
                "method_display": method_meta["label"],
                "method_kind": method_meta["kind"],
                "requirements_raw": requirements,
                "requirements_display": requirements_display,
                "requirements_compact": requirements_compact,
                "target_exists": False,
            }
        )

    spawn_entries = _parse_json_list((row.get("spawn_entries_json") or "").strip())
    for spawn_index, spawn in enumerate(spawn_entries, start=1):
        spawn["condition_pretty"] = _format_conditions_text(spawn.get("condition_json"))
        spawn["anticondition_pretty"] = _format_conditions_text(spawn.get("anticondition_json"))
        spawn["presets_pretty"] = _format_presets_text(spawn.get("presets"))
        _decorate_spawn_entry(spawn, spawn_index)
    drops = _parse_json_list((row.get("drops_json") or "").strip())
    for drop in drops:
        drop["item_id"] = (drop.get("item_id") or "").strip().lower()
        drop["display_name"] = (drop.get("display_name") or drop.get("item_id") or "Unknown item").strip()
        drop["quantity"] = str(drop.get("quantity") or "1").strip()
        drop["percentage_display"] = str(drop.get("percentage_display") or "100%").strip()
        drop["icon_url"] = (drop.get("icon_url") or "").strip()

    ability_1 = (row.get("ability_1") or "").strip()
    ability_2 = (row.get("ability_2") or "").strip()
    hidden_ability = (row.get("hidden_ability") or "").strip()

    ability_1_meta = ability_index.get(_norm_lookup_id(ability_1), {})
    ability_2_meta = ability_index.get(_norm_lookup_id(ability_2), {})
    hidden_ability_meta = ability_index.get(_norm_lookup_id(hidden_ability), {})

    ability_1_desc = (ability_1_meta.get("description") or "").strip()
    ability_2_desc = (ability_2_meta.get("description") or "").strip()
    hidden_ability_desc = (hidden_ability_meta.get("description") or "").strip()
    ability_1_display = (ability_1_meta.get("name") or ability_1).strip()
    ability_2_display = (ability_2_meta.get("name") or ability_2).strip()
    hidden_ability_display = (hidden_ability_meta.get("name") or hidden_ability).strip()
    stat_rows, stat_total = _build_stat_rows(row)
    ride_styles = _extract_ride_styles(row, species, form)

    entry = {
        "entry_slug": entry_slug,
        "species_slug": species_slug,
        "species_id": species_id,
        "species_name": species,
        "species_display_name": species_display_name,
        "form_name": form,
        "form_is_base": form_is_base,
        "form_is_default": str(row.get("form_is_default", "")).lower() in {"true", "1"},
        "form_order": _to_int(row["form_order"]) if str(row.get("form_order", "")).strip() else (0 if form_is_base else 1),
        "form_display_suffix": form_display_suffix,
        "form_slug": form_slug,
        "form_aliases": form_aliases,
        "dex_number": (row.get("dex_number") or "?").strip(),
        "region_id": (row.get("region_id") or "").strip(),
        "region": (row.get("region") or "").strip(),
        "type_1": _normalize_type_name((row.get("type_1") or "").strip()),
        "type_2": _normalize_type_name((row.get("type_2") or "").strip()),
        "type_1_meta": _build_type_meta((row.get("type_1") or "").strip()),
        "type_2_meta": _build_type_meta((row.get("type_2") or "").strip()),
        "ride_styles": ride_styles,
        "ride_seats": _extract_ride_seats(row),
        "height_display": _format_species_measurement(row.get("height"), "m"),
        "weight_display": _format_species_measurement(row.get("weight"), "kg"),
        "ability_1": ability_1,
        "ability_2": ability_2,
        "hidden_ability": hidden_ability,
        "ability_1_display": ability_1_display,
        "ability_2_display": ability_2_display,
        "hidden_ability_display": hidden_ability_display,
        "ability_1_desc": ability_1_desc,
        "ability_2_desc": ability_2_desc,
        "hidden_ability_desc": hidden_ability_desc,
        "moves": (row.get("moves") or "").strip(),
        "moves_level": (row.get("moves_level") or "").strip(),
        "moves_tm": (row.get("moves_tm") or "").strip(),
        "moves_egg": (row.get("moves_egg") or "").strip(),
        "moves_tutor": (row.get("moves_tutor") or "").strip(),
        "moves_other": (row.get("moves_other") or "").strip(),
        "moves_level_items": _parse_moves_list((row.get("moves_level_json") or "").strip(), move_index, shared=shared_moves),
        "moves_tm_items": _parse_moves_list((row.get("moves_tm_json") or "").strip(), move_index, shared=shared_moves),
        "moves_egg_items": _parse_moves_list((row.get("moves_egg_json") or "").strip(), move_index, shared=shared_moves),
        "moves_tutor_items": _parse_moves_list((row.get("moves_tutor_json") or "").strip(), move_index, shared=shared_moves),
        "moves_other_items": _parse_moves_list((row.get("moves_other_json") or "").strip(), move_index, shared=shared_moves),
        "evolution_methods": (row.get("evolution_methods") or "").strip(),
        "evolutions": evolutions,
        "pre_evolutions": [],
        "stat_hp": (row.get("stat_hp") or "").strip(),
        "stat_attack": (row.get("stat_attack") or "").strip(),
        "stat_defense": (row.get("stat_defense") or "").strip(),
        "stat_special_attack": (row.get("stat_special_attack") or "").strip(),
        "stat_special_defense": (row.get("stat_special_defense") or "").strip(),
        "stat_speed": (row.get("stat_speed") or "").strip(),
        "stat_rows": stat_rows,
        "stat_total": stat_total,
        "biomes": (row.get("biomes") or "").strip(),
        "rarity": (row.get("rarity") or "").strip(),
        "description": (row.get("description") or "").strip(),
        "description_key": (row.get("description_key") or "").strip(),
        "model_url": "",
        "image_url": "/static/images/fallback.png",
        "spawn_entries": spawn_entries,
        "drops": drops,
        "item_cosmetics": _parse_json_list((row.get("item_cosmetics_json") or "").strip()),
        "interactions": _parse_json_list((row.get("interactions_json") or "").strip()),
    }
    for interaction in entry["interactions"]:
        try:
            seconds = float(interaction.get("cooldown_ticks", 0)) / 20
        except (TypeError, ValueError):
            seconds = 0
        interaction["cooldown_display"] = (f"{seconds / 60:g} min" if seconds >= 60 else f"{seconds:g} sec") if seconds > 0 else ""
    if prepare_search:
        _prepare_search_cache(entry)
    return entry


def _prepare_search_cache(entry: Dict[str, Any], family_terms=()) -> None:
    move_tokens: List[str] = [entry.get("moves", "")]
    for bucket in [
        "moves_level_items",
        "moves_tm_items",
        "moves_egg_items",
        "moves_tutor_items",
        "moves_other_items",
    ]:
        for mv in entry.get(bucket, []):
            if not isinstance(mv, dict):
                continue
            move_tokens.extend(
                [
                    mv.get("move", ""),
                    mv.get("display_name", ""),
                    mv.get("learn_method", ""),
                ]
            )
    drop_tokens: List[str] = []
    for drop in entry.get("drops", []):
        if not isinstance(drop, dict):
            continue
        drop_tokens.extend([drop.get("item_id", ""), drop.get("display_name", "")])

    field_parts = {
        "name": [
            entry.get("species_id", ""),
            entry.get("species_name", ""),
            entry.get("species_display_name", ""),
            entry.get("form_name", ""),
            entry.get("entry_slug", ""),
            entry.get("species_slug", ""),
            entry.get("form_slug", ""),
        ],
        "type": [entry.get("type_1", ""), entry.get("type_2", "")],
        "ability": [
            entry.get("ability_1", ""),
            entry.get("ability_2", ""),
            entry.get("hidden_ability", ""),
            entry.get("ability_1_display", ""),
            entry.get("ability_2_display", ""),
            entry.get("hidden_ability_display", ""),
        ],
        "moves": move_tokens,
        "drops": drop_tokens,
        "evolution": [entry.get("evolution_methods", "")],
        "region": [entry.get("region", ""), entry.get("region_id", "")],
    }
    search_map = {scope: _build_search_scope(parts) for scope, parts in field_parts.items()}
    search_map["all"] = _merge_search_scopes(list(search_map.values()))
    if family_terms:
        search_map["evolution"] = _build_search_scope([entry.get("evolution_methods", ""), *family_terms])
    entry["_search"] = search_map


def _evolution_family_terms(entries):
    graph, names = defaultdict(set), defaultdict(set)
    for entry in entries:
        species = entry['species_id']
        names[species].update(str(entry.get(key) or '') for key in (
            'species_id', 'species_name', 'species_display_name'))
        for evolution in entry.get('evolutions', []):
            target = evolution.get('target_species_id') or _norm_lookup_id(evolution.get('target_species_name', ''))
            if target:
                graph[species].add(target)
                graph[target].add(species)
    families, visited = {}, set()
    for species in names:
        if species in visited:
            continue
        family, pending = set(), [species]
        while pending:
            member = pending.pop()
            if member in family:
                continue
            family.add(member)
            pending.extend(graph[member] - family)
        visited.update(family)
        terms = tuple(sorted({name for member in family for name in names.get(member, ()) if name}))
        for member in family:
            families[member] = terms
    return families


def _attach_evolution_relations(entries: List[Dict[str, Any]]) -> None:
    index = {_entry_key(e.get("species_id", e["species_name"]), e["form_name"]): e for e in entries}
    species_forms: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for entry in entries:
        species_forms[entry.get("species_id", entry["species_name"]).strip().lower()].append(entry)
    pre_map: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)

    for entry in entries:
        for evo in entry["evolutions"]:
            target_species = evo.get("target_species_name", "").strip()
            target_species_id = evo.get("target_species_id", "").strip() or _norm_lookup_id(target_species)
            target_form = evo.get("target_form_name", "Base").strip() or "Base"
            if not target_species_id:
                continue
            resolved_species, resolved_form, resolved_exists = _resolve_target_form_name(target_species_id, target_form, species_forms)
            if resolved_exists:
                target_species_id = resolved_species
                target_form = resolved_form
                target_entry = index.get(_entry_key(target_species_id, target_form))
                target_species = (target_entry or {}).get("species_display_name") or (target_entry or {}).get("species_name") or target_species
                evo["target_species_id"] = target_species_id
                evo["target_species_name"] = target_species
                evo["target_form_name"] = target_form
                evo["target_species_slug"] = (target_entry or {}).get("species_slug", slugify(target_species))
                evo["target_form_slug"] = _form_route_slug(target_form)
                evo["target_slug"] = (target_entry or {}).get(
                    "entry_slug",
                    _entry_route_slug(slugify(target_species), _form_route_slug(target_form)),
                )
            target_key = _entry_key(target_species_id, target_form)
            evo["target_exists"] = target_key in index

            pre_map[target_key].append(
                {
                    "species_id": entry.get("species_id", ""),
                    "species_name": entry["species_display_name"] or entry["species_name"],
                    "form_name": entry["form_name"],
                    "entry_slug": entry["entry_slug"],
                    "species_slug": entry["species_slug"],
                    "form_slug": entry["form_slug"],
                    "evolution_id": evo.get("evolution_id", ""),
                    "method": evo.get("method", ""),
                    "method_display": evo.get("method_display", ""),
                    "method_kind": evo.get("method_kind", "special"),
                    "requirements_raw": evo.get("requirements_raw"),
                    "requirements_display": evo.get("requirements_display", [])
                    or _format_evolution_requirements(evo.get("requirements_raw")),
                    "requirements_compact": evo.get("requirements_compact", [])
                    or _compact_evolution_requirements(evo.get("requirements_raw")),
                }
            )

    for entry in entries:
        key = _entry_key(entry.get("species_id", entry["species_name"]), entry["form_name"])
        dedup: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        for pre in pre_map.get(key, []):
            dedup_key = (
                pre["entry_slug"],
                pre.get("evolution_id", ""),
                pre.get("method", ""),
            )
            existing = dedup.get(dedup_key)
            if not existing:
                dedup[dedup_key] = pre
                continue

            existing_reqs = existing.get("requirements_display") or []
            new_reqs = pre.get("requirements_display") or []

            if not existing_reqs and new_reqs:
                dedup[dedup_key] = pre
                continue

            if existing_reqs and new_reqs:
                merged = list(existing_reqs)
                seen_req = {json.dumps(req, ensure_ascii=False, sort_keys=True) for req in merged}
                for req in new_reqs:
                    token = json.dumps(req, ensure_ascii=False, sort_keys=True)
                    if token in seen_req:
                        continue
                    seen_req.add(token)
                    merged.append(req)
                existing["requirements_display"] = merged

            existing_compact = existing.get("requirements_compact") or []
            new_compact = pre.get("requirements_compact") or []
            if existing_compact and new_compact:
                compact_merged = list(existing_compact)
                seen_compact = {
                    json.dumps(requirement, ensure_ascii=False, sort_keys=True)
                    for requirement in compact_merged
                }
                for requirement in new_compact:
                    token = json.dumps(requirement, ensure_ascii=False, sort_keys=True)
                    if token in seen_compact:
                        continue
                    seen_compact.add(token)
                    compact_merged.append(requirement)
                existing["requirements_compact"] = compact_merged
            elif new_compact:
                existing["requirements_compact"] = list(new_compact)
        entry["pre_evolutions"] = list(dedup.values())


def _is_missing_text(value: Any) -> bool:
    text = (value or "").strip() if isinstance(value, str) else str(value or "").strip()
    return text in {"", "?"}


def _is_missing_stat_text(value: Any) -> bool:
    text = (value or "").strip() if isinstance(value, str) else str(value or "").strip()
    return text in {"", "?", "0", "0.0"}


def _is_missing_list(value: Any) -> bool:
    return not isinstance(value, list) or len(value) == 0


def _is_fallback_image(url: str) -> bool:
    return (url or "").strip().endswith("/fallback.png")


def _entry_media_cache_key(entry: Dict[str, Any]) -> Tuple[str, str, Tuple[str, ...]]:
    aliases = tuple(sorted({str(v).strip().lower() for v in entry.get("form_aliases", []) if str(v).strip()}))
    return (
        str(entry.get("species_name", "")).strip().lower(),
        str(entry.get("form_name", "Base")).strip().lower() or "base",
        aliases,
    )


def _media_asset_signature() -> List[int]:
    count = 0
    total_size = 0
    newest_mtime = 0
    for root in (STATIC_MODELS_DIR, STATIC_IMAGES_DIR):
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            count += 1
            total_size += int(stat.st_size)
            newest_mtime = max(newest_mtime, int(stat.st_mtime_ns))
    return [count, total_size, newest_mtime]


def _restore_media_cache() -> None:
    if not MEDIA_CACHE_PATH.exists():
        return
    try:
        payload = json.loads(MEDIA_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return
    if payload.get("version") != MEDIA_CACHE_VERSION or payload.get("asset_signature") != _media_asset_signature():
        return
    restored: Dict[Tuple[str, str, Tuple[str, ...]], Tuple[str, str]] = {}
    for item in payload.get("entries", []):
        if not isinstance(item, dict):
            continue
        raw_key = item.get("key")
        if not isinstance(raw_key, list) or len(raw_key) != 3 or not isinstance(raw_key[2], list):
            continue
        key = (str(raw_key[0]), str(raw_key[1]), tuple(str(value) for value in raw_key[2]))
        restored[key] = (str(item.get("model_url") or ""), str(item.get("image_url") or "/static/images/fallback.png"))
    with _MEDIA_CACHE_LOCK:
        _MEDIA_CACHE.update(restored)


def _save_media_cache() -> None:
    with _MEDIA_CACHE_FILE_LOCK:
        with _MEDIA_CACHE_LOCK:
            entries = [
                {
                    "key": [key[0], key[1], list(key[2])],
                    "model_url": value[0],
                    "image_url": value[1],
                }
                for key, value in sorted(_MEDIA_CACHE.items())
            ]
        payload = {
            "version": MEDIA_CACHE_VERSION,
            "asset_signature": _media_asset_signature(),
            "entries": entries,
        }
        try:
            MEDIA_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            temporary_path = MEDIA_CACHE_PATH.with_suffix(".tmp")
            temporary_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            temporary_path.replace(MEDIA_CACHE_PATH)
        except OSError:
            return


def _hydrate_entry_media(entry: Dict[str, Any]) -> None:
    if entry.get("pack_model_url"):
        entry["model_url"] = entry["pack_model_url"]
        return
    key = _entry_media_cache_key(entry)
    with _MEDIA_CACHE_LOCK:
        cached = _MEDIA_CACHE.get(key)
    if cached is None:
        species = str(entry.get("species_name", "")).strip()
        form = str(entry.get("form_name", "Base")).strip() or "Base"
        aliases = [str(v).strip() for v in entry.get("form_aliases", []) if str(v).strip()]
        form_is_base = form.lower() == "base"

        model_url = ""
        image_url = "/static/images/fallback.png"

        if form_is_base:
            # Base form behavior remains simple.
            model_url = _resolve_local_model_url(species, form, aliases, allow_base_fallback=True)
            image_url = _resolve_local_image_url(species, form, allow_base_fallback=True)
        else:
            # Priority:
            # form model > form image > base model > base image > generic fallback
            form_model_url = _resolve_local_model_url(species, form, aliases, allow_base_fallback=False)
            if form_model_url:
                model_url = form_model_url
                image_url = _resolve_local_image_url(species, form, allow_base_fallback=False)
                if _is_fallback_image(image_url):
                    image_url = _resolve_local_image_url(species, "Base", allow_base_fallback=True)
            else:
                form_image_url = _resolve_local_image_url(species, form, allow_base_fallback=False)
                if not _is_fallback_image(form_image_url):
                    model_url = ""
                    image_url = form_image_url
                else:
                    base_model_url = _resolve_local_model_url(species, "Base", None, allow_base_fallback=True)
                    if base_model_url:
                        model_url = base_model_url
                        image_url = _resolve_local_image_url(species, "Base", allow_base_fallback=True)
                    else:
                        model_url = ""
                        image_url = _resolve_local_image_url(species, "Base", allow_base_fallback=True)

        cached = (model_url, image_url)
        with _MEDIA_CACHE_LOCK:
            existing = _MEDIA_CACHE.get(key)
            if existing is None:
                _MEDIA_CACHE[key] = cached
            else:
                cached = existing
    entry["model_url"], entry["image_url"] = cached


def _hydrate_entries_media(entries: List[Dict[str, Any]]) -> None:
    if not entries:
        return

    pending: List[Dict[str, Any]] = []
    for entry in entries:
        if entry.get("pack_model_url"):
            entry["model_url"] = entry["pack_model_url"]
            continue
        key = _entry_media_cache_key(entry)
        with _MEDIA_CACHE_LOCK:
            cached = _MEDIA_CACHE.get(key)
        if cached is not None:
            entry["model_url"], entry["image_url"] = cached
        else:
            pending.append(entry)

    if not pending:
        return

    if len(pending) == 1:
        _hydrate_entry_media(pending[0])
        return

    workers = max(1, min(_MEDIA_RESOLVE_WORKERS, len(pending)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="media-hydrate") as pool:
        list(pool.map(_hydrate_entry_media, pending))


def _media_warmer_order(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    base = _base_species_entries(entries)
    base_keys = {(entry.get("species_name", ""), entry.get("form_name", "")) for entry in base}
    forms = [entry for entry in entries if (entry.get("species_name", ""), entry.get("form_name", "")) not in base_keys]
    return base + forms


def _media_prewarm_worker(entries: List[Dict[str, Any]], token: int) -> None:
    global _MEDIA_WARMER_THREAD
    ordered_entries = _media_warmer_order(entries)
    batch_size = max(8, _MEDIA_RESOLVE_WORKERS * 3)
    for idx in range(0, len(ordered_entries), batch_size):
        with _MEDIA_WARMER_LOCK:
            if token != _MEDIA_WARMER_TOKEN:
                return
        _hydrate_entries_media(ordered_entries[idx : idx + batch_size])

    _save_media_cache()
    with _MEDIA_WARMER_LOCK:
        if token == _MEDIA_WARMER_TOKEN:
            _MEDIA_WARMER_THREAD = None


def _ensure_media_prewarm(entries: List[Dict[str, Any]], csv_sig: Tuple[int, int] | None, index_sig: Tuple[int, int] | None) -> None:
    global _MEDIA_WARMER_THREAD
    global _MEDIA_WARMER_TOKEN
    global _MEDIA_WARMER_SIG

    sig = (csv_sig, index_sig)
    with _MEDIA_WARMER_LOCK:
        if _MEDIA_WARMER_THREAD is not None and _MEDIA_WARMER_THREAD.is_alive() and _MEDIA_WARMER_SIG == sig:
            return

        _MEDIA_WARMER_TOKEN += 1
        token = _MEDIA_WARMER_TOKEN
        _MEDIA_WARMER_SIG = sig
        worker = threading.Thread(
            target=_media_prewarm_worker,
            args=(entries, token),
            daemon=True,
            name="media-prewarm",
        )
        _MEDIA_WARMER_THREAD = worker
        worker.start()


def _inherit_missing_from_base(entries: List[Dict[str, Any]]) -> None:
    by_species = _get_species_groups(entries)
    for species_slug, forms in by_species.items():
        if not forms:
            continue
        base = next((e for e in forms if e.get("form_name", "").lower() == "base"), forms[0])

        for entry in forms:
            if entry is base:
                continue

            # Dex/types
            if _is_missing_text(entry.get("dex_number")) and not _is_missing_text(base.get("dex_number")):
                entry["dex_number"] = base["dex_number"]
            if _is_missing_text(entry.get("region_id")) and not _is_missing_text(base.get("region_id")):
                entry["region_id"] = base["region_id"]
            if _is_missing_text(entry.get("region")) and not _is_missing_text(base.get("region")):
                entry["region"] = base["region"]
            has_declared_type = not _is_missing_text(entry.get("type_1")) or not _is_missing_text(entry.get("type_2"))
            if _is_missing_text(entry.get("type_1")) and not _is_missing_text(base.get("type_1")):
                entry["type_1"] = base["type_1"]
                if base.get("type_1_meta", {}).get("name"):
                    entry["type_1_meta"] = dict(base["type_1_meta"])
            if not has_declared_type:
                if not _is_missing_text(base.get("type_2")):
                    entry["type_2"] = base["type_2"]
                if base.get("type_2_meta", {}).get("name"):
                    entry["type_2_meta"] = dict(base["type_2_meta"])

            # Abilities + labels/tooltips
            has_declared_ability = (
                not _is_missing_text(entry.get("ability_1"))
                or not _is_missing_text(entry.get("ability_2"))
                or not _is_missing_text(entry.get("hidden_ability"))
            )
            if not has_declared_ability:
                for key in [
                    "ability_1",
                    "ability_2",
                    "hidden_ability",
                    "ability_1_display",
                    "ability_2_display",
                    "hidden_ability_display",
                    "ability_1_desc",
                    "ability_2_desc",
                    "hidden_ability_desc",
                ]:
                    if _is_missing_text(entry.get(key)) and not _is_missing_text(base.get(key)):
                        entry[key] = base[key]

            # Moves summary and parsed groups
            for key in ["moves", "moves_level", "moves_tm", "moves_egg", "moves_tutor", "moves_other"]:
                if _is_missing_text(entry.get(key)) and not _is_missing_text(base.get(key)):
                    entry[key] = base[key]
            for key in [
                "moves_level_items",
                "moves_tm_items",
                "moves_egg_items",
                "moves_tutor_items",
                "moves_other_items",
            ]:
                if _is_missing_list(entry.get(key)) and not _is_missing_list(base.get(key)):
                    entry[key] = deepcopy(base[key])

            # Evolutions
            if _is_missing_text(entry.get("evolution_methods")) and not _is_missing_text(base.get("evolution_methods")):
                entry["evolution_methods"] = base["evolution_methods"]
            if _is_missing_list(entry.get("evolutions")) and not _is_missing_list(base.get("evolutions")):
                entry["evolutions"] = deepcopy(base["evolutions"])

            # Stats + derived rows/total
            stat_keys = [
                "stat_hp",
                "stat_attack",
                "stat_defense",
                "stat_special_attack",
                "stat_special_defense",
                "stat_speed",
            ]
            for key in stat_keys:
                if _is_missing_stat_text(entry.get(key)) and not _is_missing_stat_text(base.get(key)):
                    entry[key] = base[key]
            rebuilt_rows, rebuilt_total = _build_stat_rows(entry)
            if rebuilt_total <= 0 and isinstance(base.get("stat_total"), int) and base.get("stat_total", 0) > 0:
                for key in stat_keys:
                    entry[key] = base.get(key, entry.get(key, ""))
                entry["stat_rows"] = deepcopy(base.get("stat_rows", []))
                entry["stat_total"] = base.get("stat_total", rebuilt_total)
            else:
                entry["stat_rows"] = rebuilt_rows
                entry["stat_total"] = rebuilt_total

            # Image
            if _is_missing_text(entry.get("model_url")) and not _is_missing_text(base.get("model_url")):
                entry["model_url"] = base["model_url"]
            if _is_fallback_image(entry.get("image_url", "")) and not _is_fallback_image(base.get("image_url", "")):
                entry["image_url"] = base["image_url"]


def _normalize_dataset(dataset):
    token = sightings.INDEX_CONTEXT.set(dataset.sightings)
    try:
        entries = [normalize_row(row, dataset.index.get("moves", {}), dataset.index.get("abilities", {}),
                                 prepare_search=False, shared_moves=True)
                   for row in dataset.rows]
        for row, entry in zip(dataset.rows, entries):
            if row.get("pack_model_id"):
                entry["pack_model_url"] = f"/pack-models/{dataset.key}/{row['pack_model_id']}.gltf"
            if row.get("pack_shiny_model_id"):
                entry["shiny_model_url"] = f"/pack-models/{dataset.key}/{row['pack_shiny_model_id']}.gltf"
        _disambiguate_route_slugs(entries)
        _inherit_missing_from_base(entries)
        _attach_spawn_member_links(entries)
        _attach_evolution_relations(entries)
        _attach_interaction_links(entries)
        families = _evolution_family_terms(entries)
        for entry in entries:
            _prepare_search_cache(entry, families.get(entry['species_id'], ()))
        entries.sort(key=lambda e: ((e.get("species_display_name") or e["species_name"]), e["form_name"]))
    finally:
        sightings.INDEX_CONTEXT.reset(token)
    return entries


def _prepare_dataset(dataset):
    project = addon_catalog().project
    prepared = load_views(project, dataset.key, _ReadOnlyMove)
    if prepared is None:
        entries = _normalize_dataset(dataset)
        visible = [entry for entry in entries if entry['species_id'] in dataset.visible_species]
        token = sightings.INDEX_CONTEXT.set(dataset.sightings)
        try:
            choices = _build_filter_options(visible, {}), sightings.collect_options(visible)
        finally:
            sightings.INDEX_CONTEXT.reset(token)
        save_views(project, dataset.key, entries, choices)
    else:
        entries, choices = prepared
    with _CATALOG_LOCK:
        if dataset.key not in _BROWSE_CHOICES:
            while len(_BROWSE_CHOICES) >= SELECTION_CACHE_LIMIT:
                _BROWSE_CHOICES.popitem(last=False)
        _BROWSE_CHOICES[dataset.key] = choices
        _BROWSE_CHOICES.move_to_end(dataset.key)
    return entries


def load_entries(include_base: bool = False) -> List[Dict[str, Any]]:
    if not include_base and has_request_context() and not selected_addons():
        return []
    dataset = current_dataset()
    with _CATALOG_LOCK:
        all_entries = _DATASET_ENTRIES.get(dataset.key)
        if all_entries is not None:
            _DATASET_ENTRIES.move_to_end(dataset.key)
    if all_entries is None:
        # Only builders wait for normalization. Cached pages retain access to
        # their existing selections while another visitor changes addons.
        with _NORMALIZE_LOCK:
            with _CATALOG_LOCK:
                all_entries = _DATASET_ENTRIES.get(dataset.key)
                if all_entries is None:
                    while len(_DATASET_ENTRIES) >= SELECTION_CACHE_LIMIT:
                        _DATASET_ENTRIES.popitem(last=False)
            if all_entries is None:
                all_entries = _prepare_dataset(dataset)
                with _CATALOG_LOCK:
                    _DATASET_ENTRIES[dataset.key] = all_entries
            with _CATALOG_LOCK:
                _DATASET_ENTRIES.move_to_end(dataset.key)
    # Canonical entries stay routable; only contributed species appear in browse.
    return all_entries if include_base else [entry for entry in all_entries
                                            if entry["species_id"] in dataset.visible_species]


def find_entries(
    query: str,
    entries: List[Dict[str, Any]],
    scopes: List[str] | None = None,
    limit: int | None = 50,
) -> List[Dict[str, Any]]:
    cleaned = query.strip()
    if not cleaned:
        return []

    selected = [s for s in (scopes or []) if s in SEARCH_SCOPES]
    if not selected or "all" in selected:
        selected = ["all"]

    number = re.fullmatch(r'(?:#|dex:\s*)?0*(\d+)', cleaned, re.I)
    if number and any(scope in selected for scope in ('all', 'name')):
        exact = [entry for entry in entries if _first_int(entry.get('dex_number')) == int(number[1])]
        return exact if limit is None or limit <= 0 else exact[:limit]

    matches: List[Tuple[int, int, Dict[str, Any]]] = []
    for index, entry in enumerate(entries):
        search_map = entry.get("_search", {})
        if "all" in selected:
            field = search_map.get("all", {})
            score = _search_score(cleaned, field, allow_fuzzy=False, allow_token_match=False)
            name_score = _search_score(cleaned, search_map.get("name", {}), allow_fuzzy=True)
            if name_score:
                name_score += 12
            score = max(score, name_score)
        else:
            field = _merge_search_scopes([search_map.get(scope, {}) for scope in selected if scope in SEARCH_SCOPES])
            allow_fuzzy = selected == ["name"]
            score = _search_score(cleaned, field, allow_fuzzy=allow_fuzzy)
        if score:
            matches.append((score, index, entry))

    matches.sort(key=lambda item: (-item[0], item[1]))
    out = [entry for _score, _index, entry in matches]
    if limit is None or limit <= 0:
        return out
    return out[:limit]


def _move_filter_key(move_name: str) -> str:
    text = (move_name or "").strip()
    if ":" in text:
        _, rest = text.split(":", 1)
        if rest.strip():
            text = rest.strip()
    return _norm_lookup_id(text)


def _move_learn_method(move: Dict[str, Any], bucket: str) -> str:
    method = move.get("learn_method") or move.get("method") or move.get("learnMethod") or ""
    raw_move = move.get("move", "")
    prefix = raw_move.split(":", 1)[0] if ":" in raw_move else ""
    aliases = {
        "level": "level", "levelup": "level", "lvl": "level",
        "tm": "tm", "tr": "tm", "machine": "tm",
        "egg": "egg", "tutor": "tutor", "special": "special",
        "legacy": "legacy", "evolution": "evolution", "byevolution": "evolution",
        "formchange": "form_change", "other": "other",
    }
    for value in (method, prefix):
        key = _norm_lookup_id(value)
        if key in aliases:
            return aliases[key]
        if key.isdigit():
            return "level"
    return MOVE_BUCKET_METHODS[bucket]


def _entry_move_keys(
    entry: Dict[str, Any], methods: List[str] | Tuple[str, ...] | None = None,
) -> set[str]:
    keys: set[str] = set()
    allowed_methods = set(methods) if methods is not None else None
    for bucket in MOVE_BUCKET_METHODS:
        for move in entry.get(bucket, []):
            if not isinstance(move, dict):
                continue
            if allowed_methods is not None and _move_learn_method(move, bucket) not in allowed_methods:
                continue
            for value in [move.get("move", ""), move.get("display_name", "")]:
                key = _move_filter_key(value)
                if key:
                    keys.add(key)
    return keys


def _entry_ability_keys(entry: Dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    for value in [
        entry.get("ability_1", ""),
        entry.get("ability_2", ""),
        entry.get("hidden_ability", ""),
        entry.get("ability_1_display", ""),
        entry.get("ability_2_display", ""),
        entry.get("hidden_ability_display", ""),
    ]:
        key = _norm_lookup_id(value)
        if key:
            keys.add(key)
    return keys


def _drop_filter_key(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if ":" not in text:
        text = f"minecraft:{text}"
    namespace, path = text.split(":", 1)
    namespace = re.sub(r"[^a-z0-9_.-]", "", namespace)
    path = re.sub(r"[^a-z0-9_./-]", "", path)
    return f"{namespace}:{path}" if namespace and path else ""


def _entry_drop_keys(entry: Dict[str, Any]) -> set[str]:
    return {
        key
        for drop in entry.get("drops", [])
        if isinstance(drop, dict)
        for key in [_drop_filter_key(drop.get("item_id"))]
        if key
    }


def _item_reference_key(item: dict) -> str:
    # A tag's representative item supplies an icon for the tag, not its identity.
    if str(item.get('condition_id') or '').startswith('#'):
        return ''
    return _drop_filter_key(item.get('item_id'))


def _evolution_chips(entry):
    for field in ('evolutions', 'pre_evolutions'):
        for evolution in entry.get(field, []):
            yield from evolution.get('requirements_compact', [])


def _entry_item_references(entry):
    yield from entry.get('drops', [])
    yield from entry.get('item_cosmetics', [])
    for interaction in entry.get('interactions', []):
        yield from interaction.get('inputs', [])
        yield from interaction.get('outputs', [])
        if interaction.get('cosmetic'):
            yield interaction['cosmetic']
    yield from (chip for chip in _evolution_chips(entry) if chip.get('item_id'))


def _dictionary_species_reference(section, key):
    """Resolve dex-linked entries without a standalone battle definition."""
    for pokemon in load_entries(include_base=True):
        if section == 'abilities':
            for slot in ('ability_1', 'ability_2', 'hidden_ability'):
                if _norm_lookup_id(pokemon.get(slot, '')) == key:
                    return {'id': key, 'name': pokemon.get(slot + '_display') or pokemon[slot],
                            'description': pokemon.get(slot + '_desc')}
        else:
            for bucket in MOVE_BUCKET_METHODS:
                for move in pokemon.get(bucket, []):
                    if _move_filter_key(move['move']) == key:
                        return {'id': key, 'name': move['display_name'], 'description': move['description'],
                                'type': move['type'], 'category': move['category'],
                                'power': move['power_display'], 'accuracy': move['accuracy_display']}
            for chip in _evolution_chips(pokemon):
                if chip.get('move_id') == key:
                    return {'id': key, 'name': chip['display_name'], 'description': chip['tooltip']}
    return None


def _entry_type_keys(entry: Dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    for value in [entry.get("type_1", ""), entry.get("type_2", "")]:
        key = _norm_lookup_id(value)
        if key:
            keys.add(key)
    return keys


def _dedupe_filter_values(values: List[str], limit: int | None = None) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = (value or "").strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
        if limit is not None and len(out) >= limit:
            break
    return out


def _parse_stat_bound(value: str, default: int, ceiling: int = 255) -> int:
    try:
        parsed = int(str(value).strip())
    except Exception:
        return default
    return max(0, min(ceiling, parsed))


def _parse_combo_filters(args: Any) -> Dict[str, Any]:
    stats: Dict[str, Dict[str, int]] = {}
    for stat_key, _label, min_param, max_param in STAT_FILTERS:
        ceiling = 1530 if stat_key == "stat_total" else 255
        min_value = _parse_stat_bound(args.get(min_param, ""), 0, ceiling)
        max_value = _parse_stat_bound(args.get(max_param, ""), ceiling, ceiling)
        if min_value > max_value:
            min_value, max_value = max_value, min_value
        stats[stat_key] = {
            "min": min_value,
            "max": max_value,
            "min_param": min_param,
            "max_param": max_param,
            "active": min_value > 0 or max_value < ceiling,
            "ceiling": ceiling,
        }

    return {
        "moves": _dedupe_filter_values(args.getlist("move")),
        "move_methods": [key for key, _label in MOVE_LEARN_METHODS if key in args.getlist("move_method")]
        if "move_method" in args else list(DEFAULT_MOVE_LEARN_METHODS),
        "abilities": _dedupe_filter_values(args.getlist("ability")),
        "drops": _dedupe_filter_values(args.getlist("drop")),
        "items": _dedupe_filter_values(args.getlist("item")),
        "types": _dedupe_filter_values(args.getlist("type"), limit=2),
        "regions": _dedupe_filter_values(args.getlist("region")),
        "ride_styles": _dedupe_filter_values(args.getlist("ride_style")),
        "ride_seats": _dedupe_filter_values(args.getlist("ride_seats")),
        "include_forms": (args.getlist("include_forms") or ["1"])[-1] == "1",
        "stats": stats,
        "sightings": sightings.parse_filters(args),
    }


def _has_combo_filters(filters: Dict[str, Any]) -> bool:
    if sightings.active(filters.get("sightings", {})):
        return True
    if (
        filters.get("moves")
        or filters.get("abilities")
        or filters.get("drops")
        or filters.get("items")
        or filters.get("types")
        or filters.get("regions")
        or filters.get("ride_styles")
        or filters.get("ride_seats")
    ):
        return True
    return any(stat.get("active") for stat in filters.get("stats", {}).values())


def _entry_matches_combo_filters(entry: Dict[str, Any], filters: Dict[str, Any]) -> bool:
    sighting_filters = filters.get("sightings", {})
    if sightings.active(sighting_filters) and not any(
        sightings.matches_spawn(spawn, sighting_filters) for spawn in entry.get("spawn_entries", [])
    ):
        return False
    ride_keys = {f"{ride['category']}/{ride['style']}" for ride in entry.get("ride_styles", [])}
    if filters.get("ride_styles") and not set(filters["ride_styles"]).issubset(ride_keys):
        return False
    if filters.get("ride_seats") and str(entry.get("ride_seats")) not in filters["ride_seats"]:
        return False
    selected_moves = {_norm_lookup_id(value) for value in filters.get("moves", []) if _norm_lookup_id(value)}
    if selected_moves and not selected_moves.issubset(
        _entry_move_keys(entry, filters.get("move_methods", DEFAULT_MOVE_LEARN_METHODS))
    ):
        return False

    selected_abilities = {_norm_lookup_id(value) for value in filters.get("abilities", []) if _norm_lookup_id(value)}
    if selected_abilities and not selected_abilities.issubset(_entry_ability_keys(entry)):
        return False

    selected_drops = {_drop_filter_key(value) for value in filters.get("drops", []) if _drop_filter_key(value)}
    if selected_drops and not selected_drops.issubset(_entry_drop_keys(entry)):
        return False

    selected_items = {_drop_filter_key(value) for value in filters.get("items", []) if _drop_filter_key(value)}
    if selected_items and not selected_items.issubset(_item_reference_key(item) for item in _entry_item_references(entry)):
        return False

    selected_types = {_norm_lookup_id(value) for value in filters.get("types", []) if _norm_lookup_id(value)}
    if selected_types and not selected_types.issubset(_entry_type_keys(entry)):
        return False

    selected_regions = {value.strip().lower() for value in filters.get("regions", []) if value.strip()}
    if selected_regions and (entry.get("region") or "").strip().lower() not in selected_regions:
        return False

    for stat_key, bounds in filters.get("stats", {}).items():
        if not bounds.get("active"):
            continue
        value = _to_int(entry.get(stat_key))
        if value < bounds["min"] or value > bounds["max"]:
            return False

    return True


def _apply_combo_filters(entries: List[Dict[str, Any]], filters: Dict[str, Any]) -> List[Dict[str, Any]]:
    if not _has_combo_filters(filters):
        return entries
    return [entry for entry in entries if _entry_matches_combo_filters(entry, filters)]


def _parse_browse_sort(args: Any) -> Dict[str, str]:
    sort_key = (args.get("sort") or DEFAULT_SORT_KEY).strip().lower()
    if sort_key not in SORT_KEYS:
        sort_key = DEFAULT_SORT_KEY

    sort_dir = (args.get("sort_dir") or DEFAULT_SORT_DIR).strip().lower()
    if sort_dir not in SORT_DIRECTIONS:
        sort_dir = DEFAULT_SORT_DIR

    return {"key": sort_key, "dir": sort_dir}


def _entry_name_sort_key(entry: Dict[str, Any]) -> Tuple[str, int, str]:
    species_name = (entry.get("species_display_name") or entry.get("species_name") or "").strip().lower()
    form_name = (entry.get("form_name") or "").strip().lower()
    base_rank = 0 if form_name == "base" else 1
    return (species_name, base_rank, form_name)


def _first_int(value: Any) -> int | None:
    match = re.search(r"\d+", str(value or ""))
    if not match:
        return None
    try:
        return int(match.group(0))
    except Exception:
        return None


DEX_REGION_ORDER = {region: rank for rank, region in enumerate((
    "kanto", "johto", "hoenn", "sinnoh", "unova", "kalos", "alola", "galar", "hisui", "paldea",
))}


def _entry_dex_sort_key(entry, descending=False):
    """Keep regional dex sequences together when their numbers overlap."""
    region_id = str(entry.get("region_id") or "").rsplit(":", 1)[-1].strip().casefold()
    region_name = str(entry.get("region") or "").strip().casefold()
    rank = DEX_REGION_ORDER.get(region_id, DEX_REGION_ORDER.get(region_name))
    if rank is not None:
        region = (0, -rank if descending else rank, "")
    elif region_id or region_name:
        region = (1, 0, region_name or region_id)
    else:
        region = (2, 0, "")
    number = _first_int(entry.get("dex_number"))
    ordered_number = -(number or 0) if descending else (number or 0)
    return (number is None, region, ordered_number, _entry_name_sort_key(entry), entry.get("species_slug", ""))


def _type_sort_component(value: Any, descending: bool, missing_group: int) -> Tuple[int, int, str]:
    key = _norm_lookup_id(value)
    if not key:
        return (missing_group, -1, "")
    rank = TYPE_SORT_RANK.get(key)
    if rank is not None:
        ordered_rank = (len(TYPE_ORDER) - 1 - rank) if descending else rank
        return (0, ordered_rank, "")
    return (1, 0, key)


def _sort_entries(entries: List[Dict[str, Any]], sort_state: Dict[str, str]) -> List[Dict[str, Any]]:
    sort_key = sort_state.get("key") or DEFAULT_SORT_KEY
    descending = sort_state.get("dir") == "desc"

    if sort_key == "type":
        def type_key(entry: Dict[str, Any]) -> Tuple[Tuple[int, int, str], Tuple[int, int, str], Tuple[str, int, str]]:
            return (
                _type_sort_component(entry.get("type_1"), descending, 2),
                _type_sort_component(entry.get("type_2"), descending, -1),
                _entry_name_sort_key(entry),
            )

        return sorted(entries, key=type_key)

    if sort_key == "bst":
        def bst_key(entry: Dict[str, Any]) -> Tuple[int, int, Tuple[str, int, str]]:
            total = _to_int(entry.get("stat_total"))
            missing_rank = 1 if total <= 0 else 0
            ordered_total = -total if descending else total
            return (missing_rank, ordered_total, _entry_name_sort_key(entry))

        return sorted(entries, key=bst_key)

    if sort_key == "dex":
        return sorted(entries, key=lambda entry: _entry_dex_sort_key(entry, descending))

    return sorted(entries, key=_entry_name_sort_key, reverse=descending)


def _build_filter_options(entries: List[Dict[str, Any]], filters: Dict[str, Any]) -> Dict[str, Any]:
    selected_moves = {_norm_lookup_id(value) for value in filters.get("moves", []) if _norm_lookup_id(value)}
    selected_abilities = {_norm_lookup_id(value) for value in filters.get("abilities", []) if _norm_lookup_id(value)}
    selected_drops = {_drop_filter_key(value) for value in filters.get("drops", []) if _drop_filter_key(value)}
    selected_items = {_drop_filter_key(value) for value in filters.get("items", []) if _drop_filter_key(value)}
    selected_types = {_norm_lookup_id(value) for value in filters.get("types", []) if _norm_lookup_id(value)}
    selected_regions = {value.strip().lower() for value in filters.get("regions", []) if value.strip()}

    moves: Dict[str, str] = {}
    abilities: Dict[str, str] = {}
    drops: Dict[str, str] = {}
    items: Dict[str, str] = {}
    regions: Dict[str, str] = {}
    type_keys: set[str] = set()

    for entry in entries:
        for bucket in [
            "moves_level_items",
            "moves_tm_items",
            "moves_egg_items",
            "moves_tutor_items",
            "moves_other_items",
        ]:
            for move in entry.get(bucket, []):
                if not isinstance(move, dict):
                    continue
                key = _move_filter_key(move.get("move", "")) or _move_filter_key(move.get("display_name", ""))
                label = (move.get("display_name") or move.get("move") or "").strip()
                if key and label and key not in moves:
                    moves[key] = label

        for raw_key, display_key in [
            ("ability_1", "ability_1_display"),
            ("ability_2", "ability_2_display"),
            ("hidden_ability", "hidden_ability_display"),
        ]:
            key = _norm_lookup_id(entry.get(raw_key, ""))
            label = (entry.get(display_key) or entry.get(raw_key) or "").strip()
            if key and label and key not in abilities:
                abilities[key] = label

        for drop in entry.get("drops", []):
            if not isinstance(drop, dict):
                continue
            key = _drop_filter_key(drop.get("item_id"))
            label = (drop.get("display_name") or drop.get("item_id") or "").strip()
            if key and label and key not in drops:
                drops[key] = label

        for item in _entry_item_references(entry):
            key = _item_reference_key(item)
            if key:
                items.setdefault(key, item.get('display_name') or key)

        for type_name in [entry.get("type_1", ""), entry.get("type_2", "")]:
            key = _norm_lookup_id(type_name)
            if key:
                type_keys.add(key)

        region = (entry.get("region") or "").strip()
        if region and region.lower() not in regions:
            regions[region.lower()] = region

    for key in selected_items:
        items.setdefault(key, key)
    for key in selected_moves:
        moves.setdefault(key, key)
    for key in selected_abilities:
        abilities.setdefault(key, key)
    type_order = {key: index for index, key in enumerate(TYPE_ORDER)}

    return {
        "ride_styles": [
            {"value": key, "label": label, "selected": key in filters.get("ride_styles", [])}
            for key, label in sorted({
                f"{ride['category']}/{ride['style']}": ride["label"]
                for entry in entries for ride in entry.get("ride_styles", [])
            }.items(), key=lambda item: item[1].lower())
        ],
        "ride_seats": [
            {"value": str(count), "label": f"{count} seat{'s' if count != 1 else ''}",
             "selected": str(count) in filters.get("ride_seats", [])}
            for count in sorted({entry["ride_seats"] for entry in entries if entry.get("ride_seats") is not None})
        ],
        "moves": [
            {"value": key, "label": label, "selected": key in selected_moves}
            for key, label in sorted(moves.items(), key=lambda item: item[1].lower())
        ],
        "abilities": [
            {"value": key, "label": label, "selected": key in selected_abilities}
            for key, label in sorted(abilities.items(), key=lambda item: item[1].lower())
        ],
        "drops": [
            {"value": key, "label": label, "selected": key in selected_drops}
            for key, label in sorted(drops.items(), key=lambda item: item[1].lower())
        ],
        "items": [
            {"value": key, "label": label, "selected": key in selected_items}
            for key, label in sorted(items.items(), key=lambda item: item[1].lower())
        ],
        "types": [
            {
                "value": key,
                "label": _normalize_type_name(key),
                "selected": key in selected_types,
                "meta": _build_type_meta(key),
            }
            for key in sorted(type_keys, key=lambda item: (type_order.get(item, 999), item))
        ],
        "regions": [
            {"value": label, "label": label, "selected": key in selected_regions}
            for key, label in sorted(regions.items(), key=lambda item: item[1].lower())
        ],
    }


def _browse_choices(entries):
    """Keep small shared choices so visits don't scan every learnset/spawn."""
    if not entries:
        return _build_filter_options([], {}), sightings.collect_options([])
    dataset = current_dataset()
    with _CATALOG_LOCK:
        if dataset.key in _BROWSE_CHOICES:
            _BROWSE_CHOICES.move_to_end(dataset.key)
            return _BROWSE_CHOICES[dataset.key]
    with _NORMALIZE_LOCK:
        with _CATALOG_LOCK:
            if dataset.key in _BROWSE_CHOICES:
                _BROWSE_CHOICES.move_to_end(dataset.key)
                return _BROWSE_CHOICES[dataset.key]
            while len(_BROWSE_CHOICES) >= SELECTION_CACHE_LIMIT:
                _BROWSE_CHOICES.popitem(last=False)
        token = sightings.INDEX_CONTEXT.set(dataset.sightings)
        try:
            choices = _build_filter_options(entries, {}), sightings.collect_options(entries)
        finally:
            sightings.INDEX_CONTEXT.reset(token)
        with _CATALOG_LOCK:
            _BROWSE_CHOICES[dataset.key] = choices
        return choices


def _selected_filter_options(choices, filters):
    normalizers = {
        'moves': _norm_lookup_id, 'abilities': _norm_lookup_id,
        'drops': _drop_filter_key, 'items': _drop_filter_key, 'types': _norm_lookup_id,
        'regions': lambda value: value.strip().lower(),
    }
    result = {}
    for field, options in choices.items():
        normalize = normalizers.get(field, str)
        selected = {normalize(value) for value in filters.get(field, []) if normalize(value)}
        # Copies keep a visitor's selected state out of the shared cache.
        values = [{**option, 'selected': normalize(option['value']) in selected} for option in options]
        if field in {'moves', 'abilities', 'items'}:
            known = {option['value'] for option in options}
            values.extend({'value': key, 'label': key, 'selected': True} for key in selected - known)
            values.sort(key=lambda option: option['label'].lower())
        result[field] = values
    return result


def _browse_url_args(
    query: str,
    selected_scopes: List[str],
    filters: Dict[str, Any],
    sort_state: Dict[str, str] | None = None,
    page: int | None = None,
) -> Dict[str, Any]:
    args: Dict[str, Any] = {}
    args["include_forms"] = "1" if filters.get("include_forms", True) else "0"
    # An empty value preserves an explicit selection with every method unchecked.
    args["move_method"] = filters.get("move_methods", list(DEFAULT_MOVE_LEARN_METHODS)) or [""]
    args.update(sightings.url_args(filters.get("sightings", {})))
    if query.strip():
        args["q"] = query
    if selected_scopes and selected_scopes != ["all"]:
        args["scope"] = selected_scopes
    for name, key in [
        ("move", "moves"),
        ("ability", "abilities"),
        ("drop", "drops"),
        ("item", "items"),
        ("type", "types"),
        ("region", "regions"),
        ("ride_style", "ride_styles"),
        ("ride_seats", "ride_seats"),
    ]:
        values = filters.get(key, [])
        if values:
            args[name] = values
    for _stat_key, _label, min_param, max_param in STAT_FILTERS:
        stat = filters.get("stats", {}).get(_stat_key, {})
        if stat.get("active"):
            args[min_param] = stat.get("min", 0)
            args[max_param] = stat.get("max", stat.get("ceiling", 255))
    sort_key = (sort_state or {}).get("key", DEFAULT_SORT_KEY)
    sort_dir = (sort_state or {}).get("dir", DEFAULT_SORT_DIR)
    if sort_key != DEFAULT_SORT_KEY:
        args["sort"] = sort_key
    if sort_dir != DEFAULT_SORT_DIR:
        args["sort_dir"] = sort_dir
    if page is not None and page > 1:
        args["page"] = page
    return args


@app.route("/")
def home():
    entries = load_entries() if selected_addons() else []
    base_entries = _base_species_entries(entries)
    sample_size = min(6, len(base_entries))
    featured = random.sample(base_entries, sample_size) if sample_size else []
    _hydrate_entries_media(featured)
    return render_template("home.html", featured=featured, total_entries=len(entries))


@app.route("/browse")
def browse():
    all_entries = load_entries()
    filter_choices, sighting_choices = _browse_choices(all_entries)
    query = request.args.get("q", "")
    per_page = 24
    try:
        page = int((request.args.get("page") or "1").strip())
    except Exception:
        page = 1
    if page < 1:
        page = 1
    selected_scopes = [s for s in request.args.getlist("scope") if s in SEARCH_SCOPES]
    if not selected_scopes:
        selected_scopes = ["all"]
    combo_filters = _parse_combo_filters(request.args)
    has_combo_filters = _has_combo_filters(combo_filters)
    sort_state = _parse_browse_sort(request.args)
    family_search = bool(query.strip()) and "evolution" in selected_scopes
    if family_search:
        all_entries = load_entries(include_base=True)
    entries = all_entries if combo_filters["include_forms"] else _base_species_entries(all_entries)
    if query.strip():
        entries = find_entries(query, entries, selected_scopes, limit=None)
    elif "evolution" in selected_scopes:
        entries = [entry for entry in entries if entry.get("evolutions")]
    entries = _apply_combo_filters(entries, combo_filters)
    entries = _sort_entries(entries, sort_state)
    total_matches = len(entries)
    total_pages = max(1, (total_matches + per_page - 1) // per_page) if total_matches else 1
    if page > total_pages:
        page = total_pages
    start = (page - 1) * per_page
    end = start + per_page
    paged_entries = entries[start:end]
    _hydrate_entries_media(paged_entries)

    filter_options = _selected_filter_options(filter_choices, combo_filters)
    stat_filters = [
        {
            "key": stat_key,
            "label": label,
            "min_param": min_param,
            "max_param": max_param,
            "min": combo_filters["stats"][stat_key]["min"],
            "max": combo_filters["stats"][stat_key]["max"],
            "ceiling": combo_filters["stats"][stat_key]["ceiling"],
        }
        for stat_key, label, min_param, max_param in STAT_FILTERS
    ]
    prev_page_url = (
        url_for("browse", **_browse_url_args(query, selected_scopes, combo_filters, sort_state, page - 1))
        if page > 1
        else ""
    )
    next_page_url = (
        url_for("browse", **_browse_url_args(query, selected_scopes, combo_filters, sort_state, page + 1))
        if page < total_pages
        else ""
    )
    return render_template(
        "browse.html",
        entries=paged_entries,
        query=query,
        selected_scopes=selected_scopes,
        include_forms=combo_filters["include_forms"],
        filter_options=filter_options,
        move_method_options=[
            {"value": key, "label": label, "selected": key in combo_filters["move_methods"]}
            for key, label in MOVE_LEARN_METHODS
        ],
        has_selected_moves=bool(combo_filters["moves"]),
        stat_filters=stat_filters,
        sighting_filters=sightings.build_options(all_entries, combo_filters["sightings"], choices=sighting_choices),
        sighting_biome_tags=sorted(combo_filters["sightings"].get("biome_tags", [])),
        sighting_ranges=[dict(combo_filters["sightings"][key], key=key, label=label,
                             min_param=f"sighting_{key}_min", max_param=f"sighting_{key}_max")
                         for key, label, *_ in sightings.RANGES],
        sightings_open=sightings.active(combo_filters["sightings"]) or request.args.get("sightings") == "1",
        sightings_link=request.args.get("sightings") == "1",
        sort_options=SORT_OPTIONS,
        sort_key=sort_state["key"],
        sort_dir=sort_state["dir"],
        has_combo_filters=has_combo_filters,
        prev_page_url=prev_page_url,
        next_page_url=next_page_url,
        page=page,
        per_page=per_page,
        total_matches=total_matches,
        total_pages=total_pages,
    )


@app.route("/dex/<entry_slug>")
def dex_entry(entry_slug: str):
    entries = load_entries(include_base=True)

    by_entry_slug = {entry["entry_slug"]: entry for entry in entries}
    by_species_slug = _get_species_groups(entries)

    species_forms = by_species_slug.get(entry_slug)
    if species_forms:
        requested_form_name = request.args.get("form", "").strip()
        requested_form = _form_route_slug(requested_form_name) if requested_form_name else ""
        selected = next((e for e in species_forms if e.get("form_slug") == requested_form), None)
        if not selected and requested_form_name:
            species_id = species_forms[0].get("species_id", species_forms[0]["species_name"])
            _species, resolved_form, found = _resolve_target_form_name(
                species_id, requested_form_name, {species_id: species_forms},
            )
            if found:
                selected = next((e for e in species_forms if e["form_name"] == resolved_form), None)
        if not selected:
            selected = species_forms[0]
        _hydrate_entries_media(species_forms)

        return render_template(
            "entry.html",
            entry=selected,
            forms=species_forms,
            selected_form_slug=selected["form_slug"],
            base_only=selected["species_id"] not in current_dataset().visible_species,
            dictionary_entry_url=_dictionary_entry_url,
            neighbors=_entry_neighbors(by_species_slug, selected['species_slug']),
        )

    form_entry = by_entry_slug.get(entry_slug)
    if form_entry:
        return redirect(url_for("dex_entry", entry_slug=form_entry["species_slug"], form=form_entry["form_slug"]), code=302)

    abort(404)


def _entry_neighbors(groups, species_slug):
    species = _sort_entries([forms[0] for forms in groups.values()], {"key": "dex", "dir": "asc"})
    position = next(index for index, entry in enumerate(species) if entry['species_slug'] == species_slug)
    return {
        'previous': species[position-1] if position else None,
        'next': species[position+1] if position+1 < len(species) else None,
    }


@app.route("/api/search")
def api_search():
    entries = load_entries()
    query = request.args.get("q", "")
    results = find_entries(query, entries, limit=10)
    payload = [
        {
            "entry_slug": item["entry_slug"],
            "species_name": item["species_name"],
            "species_display_name": item["species_display_name"],
            "form_name": item["form_name"],
            "form_is_base": item.get("form_is_base", False),
            "form_display_suffix": item.get("form_display_suffix", ""),
            "dex_number": item["dex_number"],
            "type_1": item["type_1"],
            "type_2": item["type_2"],
        }
        for item in results
    ]
    return jsonify(payload)


def preload_site_cache() -> None:
    catalog = addon_catalog()
    dictionary = catalog.dictionary()
    print(f"Preloaded {sum(map(len, dictionary['sections'].values()))} dictionary entries.")
    entries = load_entries()
    if not entries:
        return
    _browse_choices(entries)
    for template in ('base.html', 'home.html', 'browse.html', 'entry.html',
                     'dictionary.html', 'dictionary_entry.html', '_dictionary_card.html'):
        app.jinja_env.get_template(template)
    initial_browse_entries = _sort_entries(_base_species_entries(entries), {"key": DEFAULT_SORT_KEY, "dir": DEFAULT_SORT_DIR})[:24]
    _hydrate_entries_media(initial_browse_entries)
    _save_media_cache()
    print(f"Preloaded {len(entries)} dex entries and {len(initial_browse_entries)} initial media records.")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Cobblemon Addon Dex")
    parser.add_argument("--sync-source", action="store_true", help="Pull official Cobblemon data before starting")
    args = parser.parse_args()
    if args.sync_source or not (BASE_DIR / "source/cobblemon/common/src/main/resources/data").exists():
        sync_source(BASE_DIR)
    preload_site_cache()
    app.run(host="0.0.0.0", port=APP_PORT, debug=False, use_reloader=False)
