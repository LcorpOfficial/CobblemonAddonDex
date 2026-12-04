"""Indexed pack layers and cached, immutable addon combinations.

Pack discovery runs once at startup (or explicit refresh). Requests only compose
cached text resources; they never crawl archives or modify shared CSV files.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import subprocess
import sys
import threading
import zipfile
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import generate_website_dex_csv as generator
from pack_media import PackMedia
from item_assets import VanillaAssets, enrich_item_icons, sync_vanilla_assets
from runtime_config import SELECTION_CACHE_LIMIT
from addon_metadata import metadata_file, read_mod_identity

BASE_DIR = Path(__file__).resolve().parent
OFFICIAL_REPOSITORY = "https://gitlab.com/cable-mc/cobblemon.git"
SPARSE_PATHS = [
    "common/src/main/resources/data",
    "common/src/main/resources/assets/cobblemon/lang",
    "common/src/main/resources/assets/cobblemon/bedrock/pokemon/resolvers",
    "common/src/main/resources/assets/cobblemon/bedrock/pokemon/models",
    "common/src/main/resources/assets/cobblemon/bedrock/pokemon/animations",
    "common/src/main/resources/assets/cobblemon/bedrock/pokemon/posers",
    "common/src/main/resources/assets/cobblemon/textures/pokemon",
    "common/src/main/resources/assets/cobblemon/textures/item",
    "common/src/main/resources/assets/cobblemon/textures/block",
    "common/src/main/resources/assets/cobblemon/models/item",
    "common/src/main/resources/assets/cobblemon/models/block",
    "common/src/main/kotlin/com/cobblemon/mod/common/pokemon",
]
SCHEMA_VERSION = 1
_BUILD_LOCK = threading.RLock()  # The inherited parser has process-local caches.


def sync_source(project: Path = BASE_DIR) -> Path:
    checkout = project / "source" / "cobblemon"
    checkout.parent.mkdir(parents=True, exist_ok=True)
    if not (checkout / ".git").exists():
        subprocess.run(["git", "clone", "--depth", "1", "--filter=blob:none", "--sparse",
                        OFFICIAL_REPOSITORY, str(checkout)], check=True)
    else:
        subprocess.run(["git", "-C", str(checkout), "pull", "--ff-only"], check=True)
    subprocess.run(["git", "-C", str(checkout), "sparse-checkout", "set", *SPARSE_PATHS], check=True)
    sync_vanilla_assets(project)
    return checkout


def read_json(content: bytes | str, label: str) -> dict:
    try:
        payload = json.loads(content.decode("utf-8-sig") if isinstance(content, bytes) else content)
        if not isinstance(payload, dict):
            raise ValueError("expected a JSON object")
        return payload
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"{label}: {exc}") from exc


def plain_text(value) -> str:
    if isinstance(value, str):
        return re.sub(r"§[0-9a-fk-or]", "", value, flags=re.I)
    if isinstance(value, list):
        return "".join(plain_text(item) for item in value)
    if isinstance(value, dict):
        return plain_text(value.get("text", value.get("translate", ""))) + plain_text(value.get("extra", []))
    return ""


def species_id(value: str) -> str:
    return generator._species_id(str(value)) if value else ""


def merge_payload(base: dict, patch: dict, *, addition=False) -> dict:
    """Preserve unspecified fields; replace lists except addition collections.

    Forms are keyed by name, so partial form overrides keep inherited fields.
    Explicit empty arrays, false and null are preserved rather than treated as
    missing. Evolution additions append, matching Cobblemon's special rule.
    """
    result = deepcopy(base)
    for key, value in patch.items():
        if key == "target":
            continue
        previous = result.get(key)
        if key == "forms" and isinstance(value, list):
            forms = deepcopy(previous) if isinstance(previous, list) else []
            for form in value:
                if not isinstance(form, dict):
                    continue
                name = str(form.get("name", form.get("id", ""))).lower()
                index = next((i for i, existing in enumerate(forms)
                              if str(existing.get("name", existing.get("id", ""))).lower() == name), None)
                if index is None:
                    forms.append(deepcopy(form))
                else:
                    forms[index] = merge_payload(forms[index], form, addition=addition)
            result[key] = forms if value or addition else []
        elif addition and key == "evolutions" and isinstance(value, list):
            result[key] = (deepcopy(previous) if isinstance(previous, list) else []) + deepcopy(value)
        elif isinstance(previous, dict) and isinstance(value, dict):
            result[key] = merge_payload(previous, value, addition=addition)
        else:
            result[key] = deepcopy(value)
    return result


@dataclass
class Layer:
    id: str
    name: str
    resources: dict[str, bytes] = field(default_factory=dict)
    icon: bytes | None = None
    warnings: list[str] = field(default_factory=list)
    fingerprint: str = ""
    mod_ids: tuple[str, ...] = ()
    legacy_ids: tuple[str, ...] = ()

    def seal(self):
        digest = hashlib.sha256()
        for path, content in sorted(self.resources.items()):
            digest.update(path.encode())
            digest.update(content)
        digest.update(self.name.encode())
        digest.update(self.icon or b"")
        digest.update("|".join(self.mod_ids).encode())
        self.fingerprint = digest.hexdigest()


def _safe_resource(path: str) -> str | None:
    normalized = path.replace("\\", "/").lstrip("/")
    parts = PurePosixPath(normalized).parts
    if ".." in parts:
        return None
    # Accept root packs, wrapped archives and src/main/resources layouts.
    for index, part in enumerate(parts):
        if part in {"data", "assets"} and len(parts) > index + 2:
            return "/".join(parts[index:]).lower()
    return None


def _load_layer(path: Path, layer_id: str, *, base=False) -> Layer:
    layer = Layer(layer_id, path.stem)
    metadata = []
    icons = {}
    mod_metadata = []
    image_files = {}

    def ingest(name: str, content: bytes):
        filename = name.replace("\\", "/").lower()
        if metadata_file(filename):
            mod_metadata.append((filename, content))
        if filename.endswith('.png'):
            image_files[filename] = content
        if filename.endswith("pack.mcmeta"):
            metadata.append((filename.count("/"), filename, content))
        elif filename.endswith("pack.png"):
            icons[filename.rsplit("/", 1)[0] if "/" in filename else ""] = content
        resource = _safe_resource(name)
        if resource:
            layer.resources[resource] = content

    def archive(content: bytes, label: str, depth=0):
        if depth > 4:
            layer.warnings.append(f"Skipped deeply nested archive: {label}")
            return
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as packed:
                for member in sorted(packed.namelist()):
                    if member.endswith("/"):
                        continue
                    lower = member.lower()
                    # Load data text, metadata and image/model assets. Sounds
                    # and unrelated classes are not needed by the website.
                    if lower.endswith((".zip", ".jar")):
                        if "showdown" not in lower:
                            archive(packed.read(member), f"{label}!/{member}", depth + 1)
                    elif lower.endswith((".json", ".mcmeta", ".png", ".gif", ".glb", ".gltf", ".bin", ".js")) or metadata_file(lower):
                        ingest(f"{label}!/{member}", packed.read(member))
        except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
            raise ValueError(f"Cannot read addon archive {label}: {exc}") from exc

    if path.is_file():
        archive(path.read_bytes(), path.name)
    else:
        for file in sorted(path.rglob("*")):
            if not file.is_file() or any(p.startswith(".") for p in file.relative_to(path).parts):
                continue
            if file.suffix.lower() in {".zip", ".jar"}:
                if not base and file.name != "showdown.zip":
                    archive(file.read_bytes(), file.relative_to(path).as_posix())
            elif file.suffix.lower() in {".json", ".mcmeta", ".png", ".gif", ".glb", ".gltf", ".bin", ".js"} or metadata_file(file.relative_to(path).as_posix()):
                ingest(file.relative_to(path).as_posix(), file.read_bytes())
    identities = []
    for filename, content in mod_metadata:
        try:
            identity = read_mod_identity(filename, content)
            if identity:
                identities.append(identity)
        except (ValueError, UnicodeError) as exc:
            layer.warnings.append(f'Cannot read mod metadata {filename}: {exc}')
    identity = min(identities, key=lambda item: item.priority) if identities and not base else None
    if identity:
        layer.mod_ids = identity.ids
        layer.id = identity.ids[0]
        layer.legacy_ids = (layer_id,) if layer_id != layer.id else ()
        layer.name = ' + '.join(plain_text(name) for name in identity.names)
        for icon in identity.icons:
            full_path = f'{identity.scope}/{icon}' if identity.scope else icon
            if full_path in image_files:
                layer.icon = image_files[full_path]
                break
        if layer.icon is None:
            layer.icon = icons.get(identity.scope)
    pack_metadata = () if identity else sorted(metadata)
    for _, filename, content in pack_metadata:
        try:
            meta = read_json(content, filename).get("pack", {})
            name = plain_text(meta.get("name") or meta.get("description")).strip()
            if name:
                layer.name = name
            parent = filename.rsplit("/", 1)[0] if "/" in filename else ""
            layer.icon = icons.get(parent)
            break
        except ValueError as exc:
            layer.warnings.append(str(exc))
    if not base and not metadata and not identity:
        layer.warnings.append("No mod or pack metadata found; using the folder or archive name.")
    if layer.icon is None and icons and not identity:
        layer.icon = icons[sorted(icons)[0]]
    layer.seal()
    return layer


def _touches(path: str, payload: dict) -> set[str]:
    if "/species/" in path:
        return {species_id(PurePosixPath(path).stem)}
    if "/species_additions/" in path:
        return {species_id(payload.get("target", ""))}
    # Direct references in spawns, resolvers, interactions and feature assignments
    # count as contributions. Evolution result references alone do not.
    relevant = ("/spawn_pool", "/habitat", "/bedrock/", "/pokemon_interactions/",
                "/species_feature_assignments/", "/dex_entries/", "/dex_additions/")
    if not any(fragment in path for fragment in relevant):
        return set()
    result = set()
    def visit(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"pokemon", "species", "target", "speciesId"}:
                    for token in item if isinstance(item, list) else [item]:
                        if isinstance(token, str):
                            if key == "pokemon":
                                explicit = re.search(r"(?:^|\s)species=([^\s]+)", token)
                                token = explicit.group(1) if explicit else token.split()[0] if token.split() else ""
                            result.add(species_id(token))
                elif isinstance(item, (list, dict)):
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    visit(payload)
    return result - {""}


@dataclass
class Dataset:
    key: str
    rows: list[dict]
    visible_species: frozenset[str]
    index: dict
    sightings: dict
    resources: dict[str, bytes]
    item_icons: dict = field(default_factory=dict)


class AddonCatalog:
    def __init__(self, project: Path = BASE_DIR):
        self.project = project
        self.lock = threading.RLock()
        self.combinations = OrderedDict()
        self.dictionaries = OrderedDict()
        self.base = Layer("base", "Cobblemon")
        self.addons = []
        self.warnings = []
        self.revision = ""
        self.dictionary_revision = ""
        self.refresh()

    def refresh(self):
        with _BUILD_LOCK, self.lock:
            checkout = self.project / "source" / "cobblemon"
            resources = checkout / "common" / "src" / "main" / "resources"
            warnings = []
            if resources.is_dir():
                base = _load_layer(resources, "base", base=True)
                showdown = resources / "data/cobblemon/showdown.zip"
                if showdown.exists():
                    base.fingerprint = hashlib.sha256(base.fingerprint.encode() + showdown.read_bytes()).hexdigest()
            else:
                base = Layer("base", "Cobblemon")
                base.seal()
                warnings.append("Base source is missing. Run python addon_data.py sync to download Cobblemon.")
            addons_dir = self.project / "addons"
            addons_dir.mkdir(parents=True, exist_ok=True)
            addons = []
            for path in sorted(addons_dir.iterdir(), key=lambda item: (item.name.casefold(), item.name)):
                if path.name.startswith(".") or not (path.is_dir() or path.suffix.lower() in {".zip", ".jar"}):
                    continue
                addon_id = re.sub(r"[^a-z0-9_-]+", "-", path.name.lower()).strip("-")
                addon_id += "-" + hashlib.sha256(path.name.encode()).hexdigest()[:8]
                try:
                    addon = _load_layer(path, addon_id)
                    if any(existing.id == addon.id for existing in addons):
                        addon.id += '-'+hashlib.sha256(path.name.encode()).hexdigest()[:8]
                        addon.warnings.append(f'Duplicate mod ID in {path.name}; keeping this addon as a separate selection.')
                    addons.append(addon)
                except ValueError as exc:
                    warnings.append(str(exc))
            self.base, self.addons, self.warnings = base, addons, warnings
            self.vanilla = VanillaAssets(self.project)
            code_signature = hashlib.sha256()
            for module in ("addon_data.py", "addon_metadata.py", "generate_website_dex_csv.py", "form_resolution.py", "pokemon_interactions.py", "item_components.py", "sightings.py", "pack_media.py", "bedrock_animation.py", "item_assets.py"):
                code_signature.update((BASE_DIR / module).read_bytes())
            self.revision = hashlib.sha256((str(SCHEMA_VERSION) + code_signature.hexdigest() + base.fingerprint + self.vanilla.signature +
                                           "".join(a.fingerprint for a in addons)).encode()).hexdigest()
            dictionary_signature = hashlib.sha256(self.revision.encode())
            for module in ('dictionary_data.py', 'item_lore.py', 'dictionary_items.py', 'item_recipes.py'):
                dictionary_signature.update((BASE_DIR / module).read_bytes())
            from item_recipes import tag_baseline_signature
            dictionary_signature.update(tag_baseline_signature(self.vanilla.version).encode())
            self.dictionary_revision = dictionary_signature.hexdigest()
            self.combinations.clear()
            self.dictionaries.clear()

    def selection(self, requested=None) -> tuple[str, ...]:
        wanted = set(requested) if requested is not None else {a.id for a in self.addons}
        return tuple(a.id for a in self.addons if a.id in wanted or any(alias in wanted for alias in a.legacy_ids))

    def _showdown(self) -> Path:
        """Extract only canonical move/ability modules, never execute addon JS."""
        root = self.project / "data" / "source_support" / self.base.fingerprint[:16]
        packed = self.project / "source/cobblemon/common/src/main/resources/data/cobblemon/showdown.zip"
        if packed.exists() and not (root / ".ready-v2").exists():
            root.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(packed) as archive:
                for entry in ("data/moves.js", "data/abilities.js", "data/items.js", "data/conditions.js",
                              "data/text/moves.js", "data/text/abilities.js", "data/text/items.js",
                              "data/mods/cobblemon/moves.js", "data/mods/cobblemon/abilities.js",
                              "data/mods/cobblemon/items.js", "data/mods/cobblemon/conditions.js"):
                    if entry in archive.namelist():
                        output = root / "showdown" / entry
                        output.parent.mkdir(parents=True, exist_ok=True)
                        output.write_bytes(archive.read(entry))
            (root / ".ready-v2").touch()
        return root

    def dictionary(self, requested=None):
        """Build independently of species compilation, caching each selection."""
        from dictionary_data import build_dictionary
        with self.lock:
            selected = self.selection(requested)
            key = hashlib.sha256((self.dictionary_revision + "|dictionary|" + "|".join(selected)).encode()).hexdigest()
            if key in self.dictionaries:
                self.dictionaries.move_to_end(key)
                return self.dictionaries[key]
        # A cold dictionary can run Node and parse many files. Cached dex and
        # dictionary requests must not wait for that work under the catalog lock.
        with _BUILD_LOCK:
            with self.lock:
                selected = self.selection(requested)
                key = hashlib.sha256((self.dictionary_revision + "|dictionary|" + "|".join(selected)).encode()).hexdigest()
                if key in self.dictionaries:
                    self.dictionaries.move_to_end(key)
                    return self.dictionaries[key]
                while len(self.dictionaries) >= SELECTION_CACHE_LIMIT:
                    self.dictionaries.popitem(last=False)
                layers = [self.base] + [a for a in self.addons if a.id in selected]
            cached = self.project / 'data/dictionary' / f'{key}.json'
            payload = None
            if cached.exists():
                try:
                    payload = read_json(cached.read_bytes(), str(cached))
                except ValueError:
                    pass
            if payload is None:
                payload = build_dictionary(layers, self._showdown(), self.vanilla, key)
                cached.parent.mkdir(parents=True, exist_ok=True)
                temporary = cached.with_suffix('.tmp')
                temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
                temporary.replace(cached)
            payload['resources'] = {path: content for layer in layers for path, content in layer.resources.items()}
            with self.lock:
                self.dictionaries[key] = payload
            return payload

    def dataset(self, requested=None) -> Dataset:
        with self.lock:
            selected = self.selection(requested)
            key = hashlib.sha256((self.revision + "|".join(selected)).encode()).hexdigest()
            if key in self.combinations:
                self.combinations.move_to_end(key)
                return self.combinations[key]
        # Serialize builds without making cached visitors wait on the catalog.
        with _BUILD_LOCK:
            with self.lock:
                selected = self.selection(requested)
                key = hashlib.sha256((self.revision + "|".join(selected)).encode()).hexdigest()
                if key in self.combinations:
                    self.combinations.move_to_end(key)
                    return self.combinations[key]
                while len(self.combinations) >= SELECTION_CACHE_LIMIT:
                    self.combinations.popitem(last=False)
            dataset = self._load_dataset(selected, key)
            with self.lock:
                self.combinations[key] = dataset
            return dataset

    def _load_dataset(self, selected, key):
        layers = [self.base] + [a for a in self.addons if a.id in selected]
        cache_file = self.project / "data" / "combinations" / f"{key}.json"
        if cache_file.exists():
            try:
                cached = read_json(cache_file.read_bytes(), str(cache_file))
                if 'merged_resources' in cached:
                    resources = {path: content for layer in layers for path, content in layer.resources.items()
                                 if not (path.endswith('.json') and
                                         any(part in path for part in ('/species/', '/species_additions/')))}
                    resources.update({path: content.encode('utf-8')
                                      for path, content in cached['merged_resources'].items()})
                    return self._dataset_payload(key, cached, resources)
            except ValueError:
                pass
        resources = {}
        species = {}
        visible = set()
        language_targets = set()
        # Determine winning addition resource locations before applying
        # layer patches, so shadowed additions never leave stale fields.
        addition_owners = {path: layer.id for layer in layers for path in layer.resources
                           if "/species_additions/" in path and path.endswith(".json")}
        for layer in layers:
            additions = []
            for path, content in sorted(layer.resources.items()):
                if '/bedrock/' in path and any(folder in path for folder in ('/animations/', '/posers/', '/models/')):
                    resources[path] = content
                    continue
                if not path.endswith(".json") or not any(fragment in path for fragment in (
                    "/species/", "/species_additions/", "/lang/", "/spawn_pool", "/habitat",
                    "/bedrock/", "/pokemon_interactions/", "/species_feature_assignments/", "/dex_entries/", "/dex_additions/")):
                    resources[path] = content
                    continue
                if "/lang/" in path:
                    if not path.endswith("/en_us.json"):
                        resources[path] = content
                        continue
                    payload = generator._read_lang_json_text(content.decode("utf-8-sig"), layer.fingerprint + path) or {}
                    if layer is not self.base:
                        for translation_key in payload:
                            match = re.search(r"\.species\.([^.]+)\.(?:name|desc|description)$", translation_key)
                            if match:
                                language_targets.add(species_id(match.group(1)))
                    if path in resources:
                        previous = read_json(resources[path], path)
                        previous.update(payload)
                        payload = previous
                    resources[path] = json.dumps(payload).encode()
                    continue
                payload = read_json(content, f"{layer.name}/{path}")
                if layer is not self.base:
                    visible.update(_touches(path, payload))
                if "/species/" in path:
                    sid = species_id(PurePosixPath(path).stem)
                    species[sid] = merge_payload(species.get(sid, {}), payload)
                elif "/species_additions/" in path:
                    # Equal resource locations shadow earlier packs. The
                    # remaining additions apply in stable addon order.
                    if addition_owners.get(path) == layer.id:
                        additions.append(payload)
                else:
                    resources[path] = content
            for payload in additions:
                target = species_id(payload.get("target", ""))
                if target in species:
                    species[target] = merge_payload(species[target], payload, addition=True)
        for sid, payload in species.items():
            resources[f"data/cobblemon/species/{sid}.json"] = json.dumps(payload).encode()
        for target in language_targets:
            candidates = [sid for sid in species if target.startswith(sid)]
            if candidates:
                visible.add(max(candidates, key=len))
        cache_file = self.project / "data" / "combinations" / f"{key}.json"
        cached = None
        if cache_file.exists():
            try:
                cached = read_json(cache_file.read_bytes(), str(cache_file))
            except ValueError:
                pass
        if cached is None:
            text_resources = {f"/{hashlib.sha256(content).hexdigest()}/{path}": content.decode("utf-8-sig")
                              for path, content in resources.items() if path.endswith((".json", ".js"))
                              and not ('/bedrock/' in path and any(folder in path for folder in ('/animations/', '/posers/', '/models/')))}
            token = generator.RESOURCE_CONTEXT.set(text_resources)
            try:
                if len(generator._PARSED_JSON_CACHE) > 32768:
                    generator._clear_source_discovery_caches()
                root = self._showdown()
                translations = generator._collect_translations(root)
                rows = generator.build_rows(root, translations)
                item_icons = enrich_item_icons(rows,resources,self.vanilla,key)
                media = PackMedia(resources)
                visible.update(media.affected_species({path for layer in layers[1:] for path in layer.resources}))
                # Keep the on-disk cache compact and JSON serializable.
                for row in rows:
                    reference = media.resolve(row)
                    if reference:
                        row["pack_geometry"] = reference.geometry
                        row["pack_texture"] = reference.texture
                        row["pack_model_spec"] = reference.spec()
                        row["pack_model_id"] = hashlib.sha256(json.dumps(reference.spec(), sort_keys=True).encode()).hexdigest()[:24]
                    shiny_reference = media.resolve(row, shiny=True)
                    if shiny_reference and shiny_reference != reference:
                        row["pack_shiny_model_spec"] = shiny_reference.spec()
                        row["pack_shiny_model_id"] = hashlib.sha256(json.dumps(shiny_reference.spec(), sort_keys=True).encode()).hexdigest()[:24]
                    for field_name in list(row):
                        if field_name.startswith("_") or field_name.startswith("raw_"):
                            row.pop(field_name)
                cached = {
                    "rows": rows,
                    "item_icons": item_icons,
                    "visible_species": sorted(visible),
                    "index": generator._collect_move_ability_index(root, translations),
                    "sightings": generator._collect_sightings_index(root, translations=translations),
                }
            finally:
                generator.RESOURCE_CONTEXT.reset(token)
                generator._clear_source_discovery_caches()
            cached['merged_resources'] = {
                path: content.decode('utf-8')
                for path, content in resources.items()
                if path.startswith('data/cobblemon/species/')
                or ('/lang/' in path and path.endswith('/en_us.json'))
            }
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache_file.with_suffix(".tmp")
            temporary.write_text(json.dumps(cached, ensure_ascii=False), encoding="utf-8")
            temporary.replace(cache_file)
        return self._dataset_payload(key, cached, resources)

    @staticmethod
    def _dataset_payload(key, cached, resources):
        # Long serialized fields repeat across forms and selections. Interning
        # preserves their exact values while avoiding another copy per dataset.
        for row in cached['rows']:
            for field, value in row.items():
                if isinstance(value, str) and len(value) >= 128:
                    row[field] = sys.intern(value)
        return Dataset(key, cached["rows"], frozenset(cached["visible_species"]), cached["index"],
                       cached["sightings"], resources, cached["item_icons"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Manage the addon dex base source and indexed data.")
    parser.add_argument("command", choices=["sync", "build"], nargs="?", default="build")
    parser.add_argument("--prebuild-models", action="store_true",
                        help="Generate regular and shiny model files before starting the website")
    parser.add_argument("--prebuild-dictionary", action="store_true",
                        help="Prepare dictionary data and item icons before starting the website")
    args = parser.parse_args()
    if args.command == "sync":
        sync_source()
    catalog = AddonCatalog()
    dataset = catalog.dataset()
    print(f"Indexed {len(catalog.addons)} addons; {len(dataset.visible_species)} contributed species; "
          f"{len(dataset.rows)} total species/form records.")
    for warning in catalog.warnings:
        print(f"Warning: {warning}")
    if args.prebuild_dictionary:
        from item_cache import prebuild_dictionary_icons

        dictionary = catalog.dictionary()
        print(f"Prepared dictionary: {sum(map(len, dictionary['sections'].values()))} entries.", flush=True)

        def icon_progress(completed, total, built):
            print(f"Preparing dictionary icons: {completed}/{total} ready ({built} generated).", flush=True)

        prebuild_dictionary_icons(dictionary, catalog.vanilla, BASE_DIR / 'data/item-icons', progress=icon_progress)
    if args.prebuild_models:
        from model_cache import prebuild_models

        def model_progress(completed, total, built):
            print(f"Preparing models: {completed}/{total} ready ({built} generated).", flush=True)

        prebuild_models(dataset, BASE_DIR / 'data/models', progress=model_progress)
