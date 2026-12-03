#!/usr/bin/env python3
"""
generate_website_dex_csv.py

Builds two CSV files by crawling filesystem + JAR data:
1) Website CSV (lean fields for runtime rendering)
2) Full dump CSV (includes raw JSON payload blobs)
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import time
import zipfile
import functools
from contextvars import ContextVar
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from form_resolution import SpeciesFormResolver, collapse_identity_forms
from evolution_requirements import with_blood_stone_event_requirement
from sightings import IGNORED_BIOME_SEARCH_TAGS
from pokemon_interactions import populate_item_features, add_interaction_appearance_rows
from item_components import ItemComponentCatalog, item_predicate
from resource_names import strip_resource_namespace

INCLUDE_CONNECTOR_CACHE = False
ITEM_ASSET_CACHE_SCHEMA_VERSION = 1
ITEM_ICON_RENDERER_VERSION = 3
_FILESYSTEM_SOURCE_PATH_CACHE: Dict[Tuple[str, str, bool], Tuple[Path, ...]] = {}
_ARCHIVE_PATH_CACHE: Dict[Tuple[str, bool], Tuple[Path, ...]] = {}
_ARCHIVE_MEMBER_CACHE: Dict[str, Tuple[Tuple[int, int], Tuple[Tuple[str, str], ...]]] = {}
_SOURCE_TEXT_CACHE: Dict[str, str] = {}
_PARSED_JSON_CACHE: Dict[str, Optional[Dict[str, Any]]] = {}

# The addon dex feeds an immutable, already composed resource inventory here.
# The original filesystem CLI remains available without this context.
RESOURCE_CONTEXT = ContextVar("dex_resources", default=None)


def _norm_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _join_sorted(values: Iterable[str]) -> str:
    cleaned = sorted({v.strip() for v in values if v and v.strip()})
    return "; ".join(cleaned)


def _decode_bytes(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _read_json_text(text: str, source_label: str) -> Optional[Dict[str, Any]]:
    if source_label in _PARSED_JSON_CACHE:
        return _PARSED_JSON_CACHE[source_label]
    try:
        payload = json.loads(text.lstrip("\ufeff"))
    except Exception as exc:
        print(f"[WARN] Failed to parse JSON from {source_label}: {exc}")
        _PARSED_JSON_CACHE[source_label] = None
        return None
    if not isinstance(payload, dict):
        _PARSED_JSON_CACHE[source_label] = None
        return None
    _PARSED_JSON_CACHE[source_label] = payload
    return payload


def _read_lang_json_text(text: str, source_label: str) -> Optional[Dict[str, Any]]:
    """Read a language JSON object, tolerating full-line ``#`` headings.

    Some hand-maintained resource packs use lines such as ``#species#`` to
    visually divide a language file.  Those lines are not valid JSON, but the
    remaining content is an ordinary language object.  Keep this leniency
    specific to language files so malformed gameplay data is still rejected.
    """
    cache_key = f"{source_label}\0lang"
    if cache_key in _PARSED_JSON_CACHE:
        return _PARSED_JSON_CACHE[cache_key]

    try:
        payload = json.loads(text.lstrip("\ufeff"))
    except Exception as original_exc:
        lines = text.lstrip("\ufeff").splitlines()
        cleaned_lines = [line for line in lines if not line.lstrip().startswith("#")]
        if len(cleaned_lines) == len(lines):
            print(f"[WARN] Failed to parse JSON from {source_label}: {original_exc}")
            _PARSED_JSON_CACHE[cache_key] = None
            return None
        try:
            payload = json.loads("\n".join(cleaned_lines))
        except Exception as exc:
            print(f"[WARN] Failed to parse JSON from {source_label}: {exc}")
            _PARSED_JSON_CACHE[cache_key] = None
            return None

    if not isinstance(payload, dict):
        _PARSED_JSON_CACHE[cache_key] = None
        return None
    _PARSED_JSON_CACHE[cache_key] = payload
    return payload


def _is_connector_cache_path(path: Path) -> bool:
    return any(part.lower() == ".connector" for part in path.parts)


def _should_skip_source_path(path: Path) -> bool:
    return not INCLUDE_CONNECTOR_CACHE and _is_connector_cache_path(path)


def _archive_path_priority(path: Path) -> Tuple[int, str]:
    parts = {part.lower() for part in path.parts}
    if "datapacks" in parts or "resourcepacks" in parts:
        return (0, str(path).lower())
    if "mods" in parts:
        return (1, str(path).lower())
    if "libraries" in parts:
        return (3, str(path).lower())
    return (2, str(path).lower())


def _clear_source_discovery_caches() -> None:
    _FILESYSTEM_SOURCE_PATH_CACHE.clear()
    _ARCHIVE_PATH_CACHE.clear()
    _ARCHIVE_MEMBER_CACHE.clear()
    _SOURCE_TEXT_CACHE.clear()
    _PARSED_JSON_CACHE.clear()


def _read_filesystem_source(path: Path) -> str:
    source_label = str(path)
    cached = _SOURCE_TEXT_CACHE.get(source_label)
    if cached is not None:
        return cached
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        text = path.read_text(encoding="latin-1")
    _SOURCE_TEXT_CACHE[source_label] = text
    return text


def _read_archive_source(zf: zipfile.ZipFile, jar_path: Path, entry_name: str) -> str:
    source_label = f"{jar_path}!/{entry_name}"
    cached = _SOURCE_TEXT_CACHE.get(source_label)
    if cached is not None:
        return cached
    text = _decode_bytes(zf.read(entry_name))
    _SOURCE_TEXT_CACHE[source_label] = text
    return text


def _filesystem_source_paths(search_root: Path, pattern: str) -> Tuple[Path, ...]:
    cache_key = (str(search_root.resolve()).lower(), pattern.lower(), INCLUDE_CONNECTOR_CACHE)
    cached = _FILESYSTEM_SOURCE_PATH_CACHE.get(cache_key)
    if cached is None:
        cached = tuple(
            path
            for path in search_root.rglob(pattern)
            if path.is_file() and not _should_skip_source_path(path)
        )
        _FILESYSTEM_SOURCE_PATH_CACHE[cache_key] = cached
    return cached


def _iter_archive_paths(search_root: Path) -> Iterable[Path]:
    cache_key = (str(search_root.resolve()).lower(), INCLUDE_CONNECTOR_CACHE)
    cached = _ARCHIVE_PATH_CACHE.get(cache_key)
    if cached is None:
        paths = [
            path
            for path in search_root.rglob("*")
            if path.is_file()
            and path.suffix.lower() in {".jar", ".zip"}
            and not _should_skip_source_path(path)
        ]
        cached = tuple(sorted(paths, key=_archive_path_priority))
        _ARCHIVE_PATH_CACHE[cache_key] = cached
    yield from cached


def _archive_members(jar_path: Path) -> Tuple[Tuple[str, str], ...]:
    try:
        resolved = jar_path.resolve()
        stat = resolved.stat()
        signature = (int(stat.st_mtime_ns), int(stat.st_size))
    except OSError:
        return ()
    cache_key = str(resolved).lower()
    cached = _ARCHIVE_MEMBER_CACHE.get(cache_key)
    if cached is not None and cached[0] == signature:
        return cached[1]
    try:
        with zipfile.ZipFile(resolved, "r") as archive:
            members = tuple(
                (entry_name, _normalize_archive_entry(entry_name))
                for entry_name in archive.namelist()
            )
    except zipfile.BadZipFile:
        print(f"[WARN] Not a valid ZIP/JAR: {jar_path}")
        members = ()
    except Exception as exc:
        print(f"[WARN] Could not open JAR {jar_path}: {exc}")
        members = ()
    _ARCHIVE_MEMBER_CACHE[cache_key] = (signature, members)
    return members


def _path_is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _asset_root_priority(path: Path) -> Tuple[int, str]:
    parts = {part.lower() for part in path.parts}
    if "datapacks" in parts or "resourcepacks" in parts:
        return (0, str(path).lower())
    if "mods" in parts:
        return (1, str(path).lower())
    if "libraries" in parts:
        return (3, str(path).lower())
    return (2, str(path).lower())


def _discover_item_filesystem_asset_roots(
    search_root: Path,
    cached_roots: Any = None,
    full_scan: bool = False,
) -> List[Path]:
    roots: Dict[str, Path] = {}

    def add_root(candidate: Path) -> None:
        try:
            resolved = candidate.resolve()
        except OSError:
            return
        if (
            resolved.name.lower() != "assets"
            or not resolved.is_dir()
            or _should_skip_source_path(resolved)
            or not _path_is_within(resolved, search_root)
        ):
            return
        roots.setdefault(str(resolved).lower(), resolved)

    if isinstance(cached_roots, list):
        for raw_path in cached_roots:
            if isinstance(raw_path, str) and raw_path.strip():
                add_root(Path(raw_path))

    targeted_patterns = (
        "assets",
        "config/*/assets",
        "config/*/*/assets",
        "kubejs/assets",
        "kubejs/*/assets",
        "mods/*/assets",
        "libraries/*/assets",
        "world/datapacks/*/assets",
        "world/datapacks/*/*/assets",
        "world/resourcepacks/*/assets",
        "resourcepacks/*/assets",
        "resources/*/assets",
        "*/datapacks/*/assets",
        "*/datapacks/*/*/assets",
        "*/resourcepacks/*/assets",
    )
    for pattern in targeted_patterns:
        for candidate in search_root.glob(pattern):
            add_root(candidate)

    if full_scan:
        for candidate in search_root.rglob("assets"):
            add_root(candidate)

    return sorted(roots.values(), key=_asset_root_priority)


def _discover_item_archive_paths(
    search_root: Path,
    cached_archive_indexes: Any = None,
    full_scan: bool = False,
) -> List[Path]:
    paths: Dict[str, Path] = {}

    def add_archive(candidate: Path, require_within_root: bool = True) -> None:
        try:
            resolved = candidate.resolve()
        except OSError:
            return
        if (
            not resolved.is_file()
            or resolved.suffix.lower() not in {".jar", ".zip"}
            or _should_skip_source_path(resolved)
            or (require_within_root and not _path_is_within(resolved, search_root))
        ):
            return
        paths.setdefault(str(resolved).lower(), resolved)

    if isinstance(cached_archive_indexes, dict):
        for raw_path in cached_archive_indexes:
            if isinstance(raw_path, str) and raw_path.strip():
                add_archive(Path(raw_path))

    for suffix in ("*.jar", "*.zip"):
        for candidate in search_root.glob(suffix):
            add_archive(candidate)

    # The data crawl already inventories every archive below the search root.
    # Reuse that per-run inventory for item assets instead of walking mods,
    # libraries, and datapacks a second time.
    for candidate in _iter_archive_paths(search_root):
        add_archive(candidate)

    return sorted(paths.values(), key=_archive_path_priority)


def _normalize_archive_entry(entry_name: str) -> str:
    return entry_name.replace("\\", "/").lstrip("/").lower()


def _loadable_archive_roots_for_fragment(folder_fragment: str) -> Tuple[str, ...]:
    fragment = folder_fragment.lower()
    if "/lang/" in fragment or "/bedrock/" in fragment:
        return ("assets/",)
    return ("data/",)


def _archive_entry_matches_fragment(entry_name: str, folder_fragment: str) -> bool:
    normalized = _normalize_archive_entry(entry_name)
    if not normalized or normalized.endswith("/"):
        return False
    if not normalized.startswith(_loadable_archive_roots_for_fragment(folder_fragment)):
        return False
    return folder_fragment.lower() in f"/{normalized}"


def _archive_entry_is_root_data(entry_name: str) -> bool:
    normalized = _normalize_archive_entry(entry_name)
    return bool(normalized and not normalized.endswith("/") and normalized.startswith("data/"))


def _is_loadable_filesystem_pack_path(path: Path, search_root: Path) -> bool:
    """Reject tooling snapshots nested inside an unpacked pack.

    Minecraft only loads the direct ``data`` and ``assets`` directories below a
    pack root.  A broad server crawl can otherwise mistake folders such as
    ``automations/baseline/data`` for active pack content.  The nearest nested
    directory with its own pack.mcmeta starts a new, independently loadable
    pack and is handled as its own boundary.
    """
    try:
        resolved_path = path.resolve()
        resolved_root = search_root.resolve()
    except OSError:
        return False

    current = resolved_path.parent
    while _path_is_within(current, resolved_root):
        if (current / "pack.mcmeta").is_file():
            try:
                relative_parts = resolved_path.relative_to(current).parts
            except ValueError:
                return False
            return bool(relative_parts and relative_parts[0].lower() in {"data", "assets"})
        if current == resolved_root:
            break
        current = current.parent
    return True


def _iter_fs_json(search_root: Path, folder_fragment: str) -> Iterable[Tuple[str, str]]:
    resources = RESOURCE_CONTEXT.get()
    if resources is not None:
        for source, text in resources.items():
            if source.lower().endswith(".json") and folder_fragment.lower() in source.lower():
                yield source, text
        return
    for path in _filesystem_source_paths(search_root, "*.json"):
        normalized = path.as_posix().lower()
        if folder_fragment not in normalized:
            continue
        if not _is_loadable_filesystem_pack_path(path, search_root):
            continue
        text = _read_filesystem_source(path)
        yield (str(path), text)


def _iter_jar_json(search_root: Path, folder_fragment: str) -> Iterable[Tuple[str, str]]:
    if RESOURCE_CONTEXT.get() is not None:
        return
    for jar_path in _iter_archive_paths(search_root):
        matching_entries = [
            entry_name
            for entry_name, normalized in _archive_members(jar_path)
            if normalized.endswith(".json")
            and _archive_entry_matches_fragment(entry_name, folder_fragment)
        ]
        if not matching_entries:
            continue
        try:
            with zipfile.ZipFile(jar_path, "r") as zf:
                for entry_name in matching_entries:
                    try:
                        text = _read_archive_source(zf, jar_path, entry_name)
                    except Exception as exc:
                        print(f"[WARN] Failed to read {jar_path}!/{entry_name}: {exc}")
                        continue
                    yield (f"{jar_path}!/{entry_name}", text)
        except Exception as exc:
            print(f"[WARN] Could not open JAR {jar_path}: {exc}")


def _iter_json_sources(search_root: Path, folder_fragment: str) -> Iterable[Tuple[str, str]]:
    yield from _iter_fs_json(search_root, folder_fragment)
    yield from _iter_jar_json(search_root, folder_fragment)


def _collect_sightings_index(search_root: Path, minecraft_client_jars=None, translations=None) -> Dict[str, Any]:
    """Export biome membership and preset requirements for runtime search."""
    tag_sources = list(_iter_json_sources(search_root, "/tags/worldgen/biome/"))
    tag_sources.extend(_iter_json_sources(search_root, "/tags/biome/"))
    # Vanilla tags may live in the client assets rather than the server crawl.
    vanilla_sources = []
    for jar in minecraft_client_jars or _discover_minecraft_client_jars():
        try:
            with zipfile.ZipFile(jar) as archive:
                for member in archive.namelist():
                    if re.fullmatch(r"data/[^/]+/tags/(?:worldgen/)?biome/.+\.json", member):
                        vanilla_sources.append((f"{jar}!/{member}", _decode_bytes(archive.read(member))))
        except (OSError, zipfile.BadZipFile):
            continue

    def priority(source):
        normalized = source.replace("\\", "/").lower()
        return (2 if "!/" not in normalized else 1 if "/datapacks/" in normalized else 0, normalized)

    tags: Dict[str, set[str]] = {}
    for source, text in vanilla_sources + sorted(tag_sources, key=lambda item: priority(item[0])):
        match = re.search(r"(?:^|/)data/([^/]+)/tags/(?:worldgen/)?biome/(.+)\.json$", source.replace("\\", "/"))
        payload = _read_json_text(text, source)
        if not match or not payload:
            continue
        tag = f"#{match[1]}:{match[2]}".lower()
        if payload.get("replace") is True or tag not in tags:
            tags[tag] = set()
        for value in payload.get("values", []):
            token = _norm_text(value.get("id") if isinstance(value, dict) else value).lower()
            if token:
                tagged = token.startswith("#")
                identifier = token.lstrip("#")
                if ":" not in identifier:
                    identifier = f"minecraft:{identifier}"
                tags[tag].add(("#" if tagged else "") + identifier)
    def expand_tags(ignored=frozenset()):
        # Fixed-point propagation handles nested tags, shared children, and cycles.
        result = {tag: {value for value in members if not value.startswith("#")} if tag not in ignored else set()
                  for tag, members in tags.items()}
        changed = True
        while changed:
            changed = False
            for tag, members in tags.items():
                if tag in ignored:
                    continue
                size = len(result[tag])
                for child in members:
                    if child.startswith("#") and child not in ignored:
                        result[tag].update(result.get(child, set()))
                changed |= size != len(result[tag])
        return result

    expanded = expand_tags()
    search_expanded = expand_tags(IGNORED_BIOME_SEARCH_TAGS)
    presets = {}
    for source, text in sorted(_iter_json_sources(search_root, "/spawn_detail_presets/"), key=lambda item: priority(item[0])):
        match = re.search(r"(?:^|/)data/([^/]+)/spawn_detail_presets/(.+)\.json$", source.replace("\\", "/"))
        payload = _read_json_text(text, source)
        if match and payload:
            identifier = f"{match[1]}:{match[2]}".lower()
            presets[identifier] = payload
            if match[1].lower() == "cobblemon":
                presets[match[2].lower()] = payload
    dimension_biomes = {}
    for dimension, suffix in (("minecraft:overworld", "overworld"), ("minecraft:the_nether", "nether"),
                              ("minecraft:the_end", "end")):
        dimension_biomes[dimension] = set().union(*(
            expanded.get(f"#{namespace}:is_{suffix}", set()) for namespace in ("minecraft", "c", "cobblemon")))

    def biomes_in(value):
        found = set()
        if isinstance(value, dict):
            if isinstance(value.get("biome"), str):
                found.add(value["biome"])
            for child in value.values():
                if isinstance(child, (dict, list)):
                    found.update(biomes_in(child))
        elif isinstance(value, list):
            for child in value:
                found.update(biomes_in(child))
        return found

    for source, text in _iter_json_sources(search_root, "/dimension/"):
        match = re.search(r"(?:^|/)data/([^/]+)/dimension/(.+)\.json$", source.replace("\\", "/"))
        payload = _read_json_text(text, source)
        if match and payload and isinstance(payload.get("generator"), dict):
            dimension_biomes.setdefault(f"{match[1]}:{match[2]}", set()).update(biomes_in(payload["generator"]))

    mod_names = {"minecraft": "Minecraft", "c": "Common", "forge": "Forge", "neoforge": "NeoForge"}
    for archive_path in _iter_archive_paths(search_root):
        members = dict((normalized, original) for original, normalized in _archive_members(archive_path))
        metadata = [key for key in ("fabric.mod.json", "meta-inf/neoforge.mods.toml", "meta-inf/mods.toml") if key in members]
        if not metadata:
            continue
        try:
            with zipfile.ZipFile(archive_path) as archive:
                names = {}
                for key in metadata:
                    text = _decode_bytes(archive.read(members[key]))
                    if key.endswith(".json"):
                        payload = json.loads(text)
                        if payload.get("id") and isinstance(payload.get("name"), str):
                            names[payload["id"]] = payload["name"]
                    else:
                        for section in re.split(r"\[\[mods\]\]", text)[1:]:
                            identifier = re.search(r"(?m)^\s*modId\s*=\s*[\"']([^\"']+)", section)
                            name = re.search(r"(?m)^\s*displayName\s*=\s*([\"'])([^\r\n]*?)\1", section)
                            if identifier and name and "${" not in name[2]:
                                names[identifier[1]] = name[2]
                for namespace, name in names.items():
                    mod_names[namespace] = name
                if len(names) == 1:
                    # Some mods use a data namespace different from their mod ID.
                    for member in members:
                        match = re.match(r"(?:data|assets)/([^/]+)/", member)
                        if match and match[1] not in {"minecraft", "c", "forge", "neoforge"}:
                            mod_names.setdefault(match[1], next(iter(names.values())))
        except (OSError, ValueError, zipfile.BadZipFile):
            continue
    translations = translations if translations is not None else _collect_translations(search_root)
    resource_names = {key: value for key, value in translations.items()
                      if key.startswith(("biome.", "block.", "item.", "structure.", "dimension.", "tag."))}
    return {"biome_tags": {tag: sorted(members) for tag, members in expanded.items()}, "presets": presets,
            "biome_search_tags": {tag: sorted(members) for tag, members in search_expanded.items()},
            "biome_tag_children": {tag: sorted(value for value in members if value.startswith("#"))
                                   for tag, members in tags.items()},
            "dimension_biomes": {key: sorted(members) for key, members in dimension_biomes.items()},
            "mod_names": mod_names, "resource_names": resource_names}


def _iter_external_lang_json(extra_root: Path) -> Iterable[Tuple[str, str]]:
    if extra_root.is_file():
        targets = [extra_root]
    elif extra_root.is_dir():
        targets = [path for path in extra_root.rglob("*.json") if path.name.lower() == "en_us.json"]
    else:
        targets = []

    for path in targets:
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            try:
                text = path.read_text(encoding="latin-1")
            except Exception:
                continue
        yield (str(path), text)


class TranslationIndex(dict):
    """Exact spelling wins; case-insensitive fallbacks preserve insertion order."""
    def __init__(self, values):
        super().__init__(values)
        self.folded = {}
        for key, value in self.items():
            self.folded.setdefault(key.lower(), value)


def _collect_translations(search_root: Path, extra_lang_roots: Optional[List[Path]] = None) -> Dict[str, str]:
    translations: Dict[str, str] = {}

    # Prefer filesystem packs first.
    for source_file, text in _iter_fs_json(search_root, "/lang/en_us.json"):
        payload = _read_lang_json_text(text, source_file)
        if not payload:
            continue
        for key, value in payload.items():
            if isinstance(key, str) and isinstance(value, str):
                translations[key] = value

    # Fill missing keys from jars.
    for source_file, text in _iter_jar_json(search_root, "/lang/en_us.json"):
        payload = _read_lang_json_text(text, source_file)
        if not payload:
            continue
        for key, value in payload.items():
            if isinstance(key, str) and isinstance(value, str) and key not in translations:
                translations[key] = value

    # Allow optional external language packs (for example vanilla Minecraft language files).
    for extra_root in extra_lang_roots or []:
        for source_file, text in _iter_external_lang_json(extra_root):
            payload = _read_lang_json_text(text, source_file)
            if not payload:
                continue
            for key, value in payload.items():
                if isinstance(key, str) and isinstance(value, str) and key not in translations:
                    translations[key] = value

    return TranslationIndex(translations)


def _translate_key(key: str, translations: Dict[str, str]) -> str:
    cleaned = _norm_text(key)
    if not cleaned:
        return ""
    if cleaned in translations:
        return translations[cleaned]

    lowered = cleaned.lower()
    if isinstance(translations, TranslationIndex):
        return translations.folded.get(lowered, "")
    for t_key, t_val in translations.items():
        if t_key.lower() == lowered:
            return t_val
    return ""


def _is_effectively_empty(value: Any) -> bool:
    if value is None:
        return True
    text = _norm_text(value)
    return text in {"", "[]", "{}"}


def _is_disabled_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, str):
        return value.strip().lower() in {"false", "0", "no", "off", "disabled"}
    return False


def _split_semicolon_tokens(value: Any) -> List[str]:
    text = _norm_text(value)
    if not text:
        return []
    return [part.strip() for part in text.split(";") if part and part.strip()]


def _parse_json_string_list(raw: Any) -> List[str]:
    text = _norm_text(raw)
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    out: List[str] = []
    for item in parsed:
        item_text = _norm_text(item)
        if item_text:
            out.append(item_text)
    return out


def _merge_semicolon_text(existing: Any, incoming: Any) -> str:
    return _join_sorted(_split_semicolon_tokens(existing) + _split_semicolon_tokens(incoming))


def _load_json_dict_list(raw: Any) -> List[Dict[str, Any]]:
    text = _norm_text(raw)
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _merge_evolutions_json(existing: Any, incoming: Any) -> str:
    merged: List[Dict[str, Any]] = []
    merged_by_key: Dict[Tuple[str, str, str, str, str], Dict[str, Any]] = {}
    for bucket in [_load_json_dict_list(existing), _load_json_dict_list(incoming)]:
        for evo in bucket:
            evo_id = _norm_text(evo.get("evolution_id") or evo.get("id"))
            requirements_payload = evo.get("requirements", [])
            req_json = _json_dumps(requirements_payload if isinstance(requirements_payload, (list, dict)) else [])
            key = (
                _norm_text(evo.get("target_species_id") or evo.get("target_species_name")).lower(),
                _norm_text(evo.get("target_form_name") or "Base").lower(),
                evo_id.lower(),
                _norm_text(evo.get("method")).lower(),
                req_json,
            )
            row = merged_by_key.get(key)
            if row is None:
                target_species_id = _norm_text(evo.get("target_species_id"))
                target_species_name = _norm_text(evo.get("target_species_name"))
                row = {
                    "target_species_id": target_species_id or _species_id(target_species_name),
                    "target_species_name": target_species_name,
                    "target_form_name": _norm_text(evo.get("target_form_name") or "Base") or "Base",
                    "method": _norm_text(evo.get("method")),
                }
                if evo_id:
                    row["evolution_id"] = evo_id
                if isinstance(requirements_payload, (list, dict)):
                    row["requirements"] = requirements_payload
                merged_by_key[key] = row
                merged.append(row)

            learnable_moves = _extract_move_name_list(
                evo.get("learnable_moves") if "learnable_moves" in evo else evo.get("learnableMoves")
            )
            if learnable_moves:
                existing_moves = _extract_move_name_list(row.get("learnable_moves"))
                seen_moves = {move.lower() for move in existing_moves}
                for move in learnable_moves:
                    move_clean = _norm_text(move)
                    if move_clean and move_clean.lower() not in seen_moves:
                        existing_moves.append(move_clean)
                        seen_moves.add(move_clean.lower())
                row["learnable_moves"] = existing_moves
            if evo.get("target_query"):
                row["target_query"] = evo["target_query"]
    return _json_dumps(merged)


def _translate_species_display_name(species_id: str, translations: Dict[str, str], fallback: str = "") -> str:
    token = _norm_id(species_id)
    translated = _translate_key(f"cobblemon.species.{token}.name", translations)
    if translated:
        return translated
    translated = _translate_key(f"cobblemon.species.name.{token}", translations)
    if translated:
        return translated
    return fallback or species_id


def _normalize_item_id(value: Any) -> str:
    cleaned = _norm_text(value).lower()
    if not cleaned:
        return ""
    if ":" not in cleaned:
        cleaned = f"minecraft:{cleaned}"
    namespace, path = cleaned.split(":", 1)
    namespace = re.sub(r"[^a-z0-9_.-]", "", namespace)
    path = re.sub(r"[^a-z0-9_./-]", "", path)
    if not namespace or not path:
        return ""
    return f"{namespace}:{path}"


def _translate_item_name(item_id: str, translations: Dict[str, str]) -> str:
    normalized = _normalize_item_id(item_id)
    if not normalized:
        return ""
    namespace, path = normalized.split(":", 1)
    translation_path = path.replace("/", ".")
    for prefix in ("item", "block"):
        translated = _translate_key(f"{prefix}.{namespace}.{translation_path}", translations)
        if translated:
            return translated
    return _title_words(path.replace("/", " ").replace("_", " ").replace("-", " "))


def _format_drop_percentage(value: Any) -> Tuple[float, str]:
    text = _norm_text(value).removesuffix("%").strip()
    if not text:
        percentage = 100.0
    else:
        try:
            percentage = float(text)
        except Exception:
            percentage = 100.0
    percentage = max(0.0, min(100.0, percentage))
    if percentage.is_integer():
        display = f"{int(percentage)}%"
    else:
        display = f"{percentage:.4f}".rstrip("0").rstrip(".") + "%"
    return percentage, display


def _format_drop_quantity(value: Any) -> str:
    if isinstance(value, dict):
        minimum = _norm_text(value.get("min") if "min" in value else value.get("minimum"))
        maximum = _norm_text(value.get("max") if "max" in value else value.get("maximum"))
        if minimum and maximum:
            return minimum if minimum == maximum else f"{minimum}–{maximum}"
        return minimum or maximum or "1"
    text = _norm_text(value)
    if not text:
        return "1"
    match = re.fullmatch(r"\s*(-?\d+)\s*[-–]\s*(-?\d+)\s*", text)
    if match:
        return match.group(1) if match.group(1) == match.group(2) else f"{match.group(1)}–{match.group(2)}"
    return text


def _extract_drops(raw: Any, translations: Dict[str, str]) -> List[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return []
    entries = raw.get("entries")
    if not isinstance(entries, list):
        return []

    table_amount = _norm_text(raw.get("amount"))
    out: List[Dict[str, Any]] = []
    seen: set[Tuple[str, str, float]] = set()
    for entry in entries:
        if isinstance(entry, str):
            entry = {"item": entry}
        if not isinstance(entry, dict):
            continue
        item_id = _normalize_item_id(entry.get("item") or entry.get("id") or entry.get("name"))
        if not item_id:
            continue
        quantity = _format_drop_quantity(
            entry.get("quantityRange")
            if "quantityRange" in entry
            else entry.get("quantity")
            if "quantity" in entry
            else entry.get("count")
        )
        percentage, percentage_display = _format_drop_percentage(
            entry.get("percentage") if "percentage" in entry else entry.get("chance")
        )
        dedupe_key = (item_id, quantity, percentage)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        out.append(
            {
                "item_id": item_id,
                "display_name": _translate_item_name(item_id, translations),
                "quantity": quantity,
                "percentage": percentage,
                "percentage_display": percentage_display,
                "table_amount": table_amount,
                "icon_url": "",
            }
        )
    return out


def _norm_id(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _norm_text(value).lower())


def _normalize_apostrophes(value: str) -> str:
    return re.sub(r"[’`´ʼʹꞌ]", "'", value or "")


def _title_words(value: str) -> str:
    parts = [part for part in (value or "").split() if part]
    out: List[str] = []
    for part in parts:
        out.append(part[:1].upper() + part[1:].lower())
    return " ".join(out)


def _format_move_stat(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "infinite" if value else "-"
    text = _norm_text(value)
    return text if text else "-"


def _iter_fs_candidate_json(search_root: Path) -> Iterable[Tuple[str, str]]:
    fragments = ["/showdown/", "/moves/", "/abilities/"]
    for path in _filesystem_source_paths(search_root, "*.json"):
        normalized = path.as_posix().lower()
        if not any(fragment in normalized for fragment in fragments):
            continue
        if not _is_loadable_filesystem_pack_path(path, search_root):
            continue
        text = _read_filesystem_source(path)
        yield (str(path), text)


def _iter_jar_candidate_json(search_root: Path) -> Iterable[Tuple[str, str]]:
    fragments = ["/showdown/", "/moves/", "/abilities/"]
    for jar_path in _iter_archive_paths(search_root):
        matching_entries = [
            entry_name
            for entry_name, normalized in _archive_members(jar_path)
            if normalized.endswith(".json")
            and _archive_entry_is_root_data(entry_name)
            and any(fragment in normalized for fragment in fragments)
        ]
        if not matching_entries:
            continue
        try:
            with zipfile.ZipFile(jar_path, "r") as zf:
                for entry_name in matching_entries:
                    try:
                        text = _read_archive_source(zf, jar_path, entry_name)
                    except Exception:
                        continue
                    yield (f"{jar_path}!/{entry_name}", text)
        except Exception:
            continue


def _iter_candidate_json(search_root: Path) -> Iterable[Tuple[str, str]]:
    resources = RESOURCE_CONTEXT.get()
    if resources is not None:
        for source, text in resources.items():
            if source.endswith(".json") and any(f in source for f in ("/showdown/", "/moves/", "/abilities/")):
                yield source, text
        return
    yield from _iter_fs_candidate_json(search_root)
    yield from _iter_jar_candidate_json(search_root)


def _iter_custom_move_js(search_root: Path) -> Iterable[Tuple[str, str]]:
    resources = RESOURCE_CONTEXT.get()
    if resources is not None:
        for source, text in resources.items():
            if source.endswith(".js") and "/moves/" in source:
                yield source, text
        return
    folder_fragment = "/data/cobblemon/moves/"
    for path in _filesystem_source_paths(search_root, "*.js"):
        normalized = "/" + path.as_posix().lstrip("/").lower()
        if folder_fragment not in normalized:
            continue
        if not _is_loadable_filesystem_pack_path(path, search_root):
            continue
        text = _read_filesystem_source(path)
        yield (str(path), text)

    for jar_path in _iter_archive_paths(search_root):
        matching_entries = [
            entry_name
            for entry_name, normalized in _archive_members(jar_path)
            if normalized.startswith(folder_fragment.lstrip("/")) and normalized.endswith(".js")
        ]
        if not matching_entries:
            continue
        try:
            with zipfile.ZipFile(jar_path, "r") as zf:
                for entry_name in matching_entries:
                    try:
                        text = _read_archive_source(zf, jar_path, entry_name)
                    except Exception:
                        continue
                    yield (f"{jar_path}!/{entry_name}", text)
        except Exception:
            continue


def _is_move_dict(value: Dict[str, Any]) -> bool:
    keys = {str(k).lower() for k in value.keys()}
    signals = {"basepower", "accuracy", "category", "type", "shortdesc", "desc", "pp", "name"}
    return any(sig in keys for sig in signals)


def _is_ability_dict(value: Dict[str, Any]) -> bool:
    keys = {str(k).lower() for k in value.keys()}
    signals = {"shortdesc", "desc", "name", "rating"}
    return any(sig in keys for sig in signals)


def _desc_for_move(move_id: str, move_name: str, payload: Dict[str, Any], translations: Dict[str, str]) -> str:
    # Language packs provide the primary description; embedded text is a fallback.
    candidates = [
        f"move.{move_id}.desc",
        f"move.{move_id}.shortDesc",
        f"cobblemon.move.{move_id}.desc",
        f"cobblemon.move.{move_id}.description",
    ]
    if move_name:
        name_id = _norm_id(move_name)
        candidates.extend(
            [
                f"move.{name_id}.desc",
                f"move.{name_id}.shortDesc",
                f"cobblemon.move.{name_id}.desc",
                f"cobblemon.move.{name_id}.description",
            ]
        )
    for key in candidates:
        text = _translate_key(key, translations)
        if text:
            return text
    for key in ["shortDesc", "desc", "description"]:
        text = _norm_text(payload.get(key))
        if text:
            return text
    return ""


def _name_for_move(move_id: str, fallback_name: str, translations: Dict[str, str]) -> str:
    translated = _translate_key(f"cobblemon.move.{move_id}", translations)
    if translated:
        return translated
    return fallback_name


def _desc_for_ability(ability_id: str, ability_name: str, payload: Dict[str, Any], translations: Dict[str, str]) -> str:
    for key in ["shortDesc", "desc", "description"]:
        text = _norm_text(payload.get(key))
        if text:
            return text

    candidates = [
        f"ability.{ability_id}.desc",
        f"ability.{ability_id}.shortDesc",
        f"cobblemon.ability.{ability_id}.desc",
        f"cobblemon.ability.{ability_id}.description",
    ]
    if ability_name:
        name_id = _norm_id(ability_name)
        candidates.extend(
            [
                f"ability.{name_id}.desc",
                f"ability.{name_id}.shortDesc",
                f"cobblemon.ability.{name_id}.desc",
                f"cobblemon.ability.{name_id}.description",
            ]
        )
    for key in candidates:
        text = _translate_key(key, translations)
        if text:
            return text
    return ""


def _name_for_ability(ability_id: str, fallback_name: str, translations: Dict[str, str]) -> str:
    translated = _translate_key(f"cobblemon.ability.{ability_id}", translations)
    if translated:
        return translated
    return fallback_name


@functools.lru_cache(maxsize=16)
def _load_showdown_export(module_path: Path, export_name: str) -> Dict[str, Any]:
    node_path = shutil.which("node")
    if not node_path or not module_path.exists():
        return {}
    script = (
        "const p=process.argv[1];"
        "const name=process.argv[2];"
        "let m=require(p);"
        "let data=(m&&m[name])||(m&&m.default&&m.default[name])||(m&&m.default)||m||{};"
        "process.stdout.write(JSON.stringify(data));"
    )
    try:
        proc = subprocess.run(
            [node_path, "-e", script, str(module_path), export_name],
            check=True,
            capture_output=True,
            text=True,
        )
        payload = json.loads(proc.stdout)
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


@functools.lru_cache(maxsize=2048)
def _load_js_object_literal(text: str) -> Optional[Dict[str, Any]]:
    node_path = shutil.which("node")
    if not node_path:
        return None
    script = (
        "const fs=require('fs');"
        "const vm=require('vm');"
        "const text=fs.readFileSync(0,'utf8');"
        "let obj=null;"
        "try{obj=vm.runInNewContext(text, {}, {timeout:100});}catch(e1){"
        " try{obj=vm.runInNewContext('(' + text + ')', {}, {timeout:100});}catch(e2){obj=null;}"
        "}"
        "if(!obj||typeof obj!=='object'){process.stdout.write('{}');process.exit(0);}"
        "process.stdout.write(JSON.stringify(obj));"
    )
    try:
        proc = subprocess.run(
            [node_path, "-e", script],
            check=True,
            capture_output=True,
            input=text,
            text=True,
            timeout=10,
        )
        payload = json.loads(proc.stdout)
        if isinstance(payload, dict):
            return payload
    except Exception:
        return None
    return None


@functools.lru_cache(maxsize=4)
def _parse_custom_moves_batch(sources: tuple) -> list:
    node_path = shutil.which("node")
    if not node_path or not sources:
        return []
    script = (
        "const fs=require('fs'),vm=require('vm');"
        "const input=JSON.parse(fs.readFileSync(0,'utf8'));"
        "const out=input.map(text=>{let obj={};"
        "try{obj=vm.runInNewContext('('+text+')',{}, {timeout:100});}catch(e){"
        "try{obj=vm.runInNewContext(text,{}, {timeout:100});}catch(e){obj={};}}"
        "return obj&&typeof obj==='object'?obj:{};});"
        "process.stdout.write(JSON.stringify(out));"
    )
    try:
        process = subprocess.run([node_path, "-e", script], input=json.dumps(sources),
                                 capture_output=True, text=True, check=True, timeout=60)
        return json.loads(process.stdout)
    except (subprocess.SubprocessError, ValueError, OSError):
        return []


def _collect_move_ability_index(search_root: Path, translations: Dict[str, str]) -> Dict[str, Any]:
    if not isinstance(translations, TranslationIndex):
        translations = TranslationIndex(translations)
    moves: Dict[str, Dict[str, str]] = {}
    abilities: Dict[str, Dict[str, str]] = {}

    def upsert_move(raw_id: str, payload: Dict[str, Any]) -> None:
        move_id = _norm_id(raw_id or _norm_text(payload.get("name")) or _norm_text(payload.get("id")))
        if not move_id:
            return
        source_name = _norm_text(payload.get("name")) or raw_id
        name = _name_for_move(move_id, source_name, translations)
        existing = moves.get(move_id, {})
        moves[move_id] = {
            "name": name or existing.get("name", ""),
            "type": _norm_text(payload.get("type")) or existing.get("type", "-") or "-",
            "category": _norm_text(payload.get("category")) or existing.get("category", "-") or "-",
            "power": _format_move_stat(payload.get("basePower") if "basePower" in payload else payload.get("power"))
            if ("basePower" in payload or "power" in payload)
            else existing.get("power", "-"),
            "accuracy": _format_move_stat(payload.get("accuracy")) if "accuracy" in payload else existing.get("accuracy", "-"),
            "tm": _norm_text(payload.get("tm") or payload.get("machine") or payload.get("tmNumber") or payload.get("num_tm"))
            or existing.get("tm", ""),
            "description": _desc_for_move(move_id, name, payload, translations) or existing.get("description", ""),
        }

    def upsert_ability(raw_id: str, payload: Dict[str, Any]) -> None:
        ability_id = _norm_id(raw_id or _norm_text(payload.get("name")) or _norm_text(payload.get("id")))
        if not ability_id:
            return
        source_name = _norm_text(payload.get("name")) or raw_id
        name = _name_for_ability(ability_id, source_name, translations)
        existing = abilities.get(ability_id, {})
        abilities[ability_id] = {
            "name": name or existing.get("name", ""),
            "description": _desc_for_ability(ability_id, name, payload, translations) or existing.get("description", ""),
        }

    # 1) Canonical showdown modules (base + cobblemon mod overrides).
    showdown_dir = search_root / "showdown" / "data"
    base_moves = _load_showdown_export(showdown_dir / "moves.js", "Moves")
    base_abilities = _load_showdown_export(showdown_dir / "abilities.js", "Abilities")
    mod_moves = _load_showdown_export(showdown_dir / "mods" / "cobblemon" / "moves.js", "Moves")
    mod_abilities = _load_showdown_export(showdown_dir / "mods" / "cobblemon" / "abilities.js", "Abilities")

    merged_moves: Dict[str, Any] = {}
    merged_moves.update(base_moves)
    merged_moves.update(mod_moves)
    for key, val in merged_moves.items():
        if isinstance(val, dict):
            upsert_move(_norm_text(key), val)

    merged_abilities: Dict[str, Any] = {}
    merged_abilities.update(base_abilities)
    merged_abilities.update(mod_abilities)
    for key, val in merged_abilities.items():
        if isinstance(val, dict):
            upsert_ability(_norm_text(key), val)

    # 1b) Datapack JS custom moves (e.g. data/cobblemon/moves/*.js), including JAR entries.
    custom_sources = list(_iter_custom_move_js(search_root))
    custom_payloads = _parse_custom_moves_batch(tuple(text for _, text in custom_sources))
    for (source_file, _text), payload in zip(custom_sources, custom_payloads):
        if isinstance(payload, dict):
            entry_path = source_file.rsplit("!/", 1)[-1]
            upsert_move(Path(entry_path).stem, payload)

    # 2) Supplemental datapack/resourcepack JSON that may define custom moves/abilities.
    for source_file, text in _iter_candidate_json(search_root):
        payload = _read_json_text(text, source_file)
        if not payload:
            continue
        source_norm = source_file.lower()

        if "moves" in payload and isinstance(payload["moves"], dict):
            for key, val in payload["moves"].items():
                if isinstance(val, dict):
                    upsert_move(_norm_text(key), val)
        if "abilities" in payload and isinstance(payload["abilities"], dict):
            for key, val in payload["abilities"].items():
                if isinstance(val, dict):
                    upsert_ability(_norm_text(key), val)

        if isinstance(payload, dict):
            if "move" in source_norm or "/moves/" in source_norm:
                for key, val in payload.items():
                    if isinstance(val, dict) and _is_move_dict(val):
                        upsert_move(_norm_text(key), val)
            if "abilit" in source_norm or "/abilities/" in source_norm:
                for key, val in payload.items():
                    if isinstance(val, dict) and _is_ability_dict(val):
                        upsert_ability(_norm_text(key), val)

        for key, val in payload.items():
            if isinstance(val, dict) and _is_move_dict(val):
                upsert_move(_norm_text(key), val)
            if isinstance(val, dict) and _is_ability_dict(val):
                upsert_ability(_norm_text(key), val)

    # 3) Ensure translation-only moves/abilities are represented.
    for t_key, t_val in translations.items():
        if not isinstance(t_key, str) or not isinstance(t_val, str):
            continue

        if t_key.startswith("cobblemon.move.") and not t_key.endswith(".desc"):
            move_id = _norm_id(t_key.removeprefix("cobblemon.move."))
            if move_id:
                existing = moves.get(move_id, {})
                moves[move_id] = {
                    "name": t_val or existing.get("name", ""),
                    "type": existing.get("type", "-"),
                    "category": existing.get("category", "-"),
                    "power": existing.get("power", "-"),
                    "accuracy": existing.get("accuracy", "-"),
                    "tm": existing.get("tm", ""),
                    "description": existing.get("description", "") or _translate_key(f"cobblemon.move.{move_id}.desc", translations),
                }

        if t_key.startswith("cobblemon.move.") and t_key.endswith(".desc"):
            move_id = _norm_id(t_key.removeprefix("cobblemon.move.").removesuffix(".desc"))
            if move_id:
                existing = moves.get(move_id, {})
                existing_desc = existing.get("description", "")
                moves[move_id] = {
                    "name": existing.get("name", ""),
                    "type": existing.get("type", "-"),
                    "category": existing.get("category", "-"),
                    "power": existing.get("power", "-"),
                    "accuracy": existing.get("accuracy", "-"),
                    "tm": existing.get("tm", ""),
                    "description": existing_desc or t_val,
                }

        if t_key.startswith("cobblemon.ability.") and not t_key.endswith(".desc"):
            ability_id = _norm_id(t_key.removeprefix("cobblemon.ability."))
            if ability_id:
                existing = abilities.get(ability_id, {})
                abilities[ability_id] = {
                    "name": t_val or existing.get("name", ""),
                    "description": existing.get("description", "") or _translate_key(f"cobblemon.ability.{ability_id}.desc", translations),
                }

        if t_key.startswith("cobblemon.ability.") and t_key.endswith(".desc"):
            ability_id = _norm_id(t_key.removeprefix("cobblemon.ability.").removesuffix(".desc"))
            if ability_id:
                existing = abilities.get(ability_id, {})
                abilities[ability_id] = {
                    "name": existing.get("name", ""),
                    "description": existing.get("description", "") or t_val,
                }

    return {"moves": moves, "abilities": abilities}


def _clean_species_name(raw: str) -> str:
    text = strip_resource_namespace(_normalize_apostrophes(raw.strip()))
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    text = text.replace("_", " ").replace("-", " ")
    text = " ".join(text.split())
    if _norm_id(text) == "typenull":
        return "Type: Null"
    return _title_words(text).strip()


def _species_token(raw: str) -> str:
    text = strip_resource_namespace(_normalize_apostrophes(_norm_text(raw))).lower()
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    text = text.replace("'", "")
    text = text.replace("_", " ").replace("-", " ").strip()
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    return " ".join(text.split())


def _species_token_compact(raw: str) -> str:
    return re.sub(r"\s+", "", _species_token(raw))


def _species_id(raw: Any) -> str:
    text = strip_resource_namespace(_norm_text(raw))
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    return _norm_id(text)


def _species_file_id_from_source(source_file: str) -> str:
    tail = source_file.replace("\\", "/").split("!/", 1)[-1]
    tail_lower = tail.lower()
    if "/species/" not in tail_lower or "/species_additions/" in tail_lower:
        return ""
    stem = tail.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    return _species_id(stem)


def _clean_form_name(raw: str) -> str:
    form = _normalize_apostrophes(raw.strip()).replace("_", " ").replace("-", " ")
    if not form:
        return "Base"
    normalized = " ".join(form.split()).lower()
    if normalized in {"base", "default", "normal", "override"}:
        return "Base"
    form = " ".join(form.split())
    return _title_words(form)


def _entry_key(species_name: str, form_name: str) -> Tuple[str, str]:
    species = _normalize_apostrophes(_norm_text(species_name)).lower().replace("'", "")
    form = _normalize_apostrophes(_norm_text(form_name)).lower().replace("'", "")
    species = " ".join(species.split())
    form = " ".join(form.split())
    return (species, form)


def _canonical_form_name_for_species(
    species_name: str,
    raw_form: str,
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
) -> str:
    cleaned = _clean_form_name(raw_form)
    if not dex_form_aliases:
        return cleaned
    species_key = _norm_text(species_name).lower()
    if not species_key:
        return cleaned
    return dex_form_aliases.get((species_key, cleaned.lower()), cleaned)


def _split_species_form_identifier(
    raw: str,
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
) -> Tuple[str, str]:
    cleaned = strip_resource_namespace(_norm_text(raw)).lower()
    cleaned = re.sub(r"^type\s*:\s*null(?=$|[\s/_-])", "typenull", cleaned)
    cleaned = cleaned.replace("/", " ").replace("_", " ").strip()
    if not cleaned:
        return ("", "Base")

    parts = re.split(r"[\s\-]+", cleaned)
    if len(parts) == 1:
        return (_clean_species_name(parts[0]), "Base")
    species_name = _clean_species_name(parts[0])
    form_name = _canonical_form_name_for_species(species_name, " ".join(parts[1:]), dex_form_aliases)
    return (species_name, form_name)


def _split_species_id_form_identifier(
    raw: str,
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
) -> Tuple[str, str]:
    species_name, form_name = _split_species_form_identifier(raw, dex_form_aliases)
    return (_species_id(species_name), form_name)


def _collect_dex_form_aliases(search_root: Path) -> Dict[Tuple[str, str], str]:
    aliases: Dict[Tuple[str, str], str] = {}

    for fragment in ["/dex_entries/", "/dex_entry_additions/", "/dex_entries_additions/"]:
        for source_file, text in _iter_json_sources(search_root, fragment):
            payload = _read_json_text(text, source_file)
            if not payload:
                continue

            species_raw = _norm_text(payload.get("speciesId") or payload.get("species") or payload.get("pokemon"))
            species_name = _clean_species_name(species_raw) if species_raw else ""

            id_suffix_form = ""
            raw_id = _norm_text(payload.get("id"))
            if raw_id:
                token = raw_id.split(":", 1)[1] if ":" in raw_id else raw_id
                if "-" in token:
                    maybe_species, maybe_form = token.split("-", 1)
                    if not species_name:
                        species_name = _clean_species_name(maybe_species)
                    id_suffix_form = _clean_form_name(maybe_form)

            if not species_name:
                continue

            canonical_forms: List[str] = []
            forms = payload.get("forms")
            if isinstance(forms, list):
                for form in forms:
                    if not isinstance(form, dict):
                        continue
                    display_form = _clean_form_name(_norm_text(form.get("displayForm") or form.get("form") or form.get("name")))
                    if not display_form or display_form.lower() == "base":
                        continue
                    canonical_forms.append(display_form)
                    aliases[(species_name.lower(), display_form.lower())] = display_form

                    unlock_forms = form.get("unlockForms")
                    if isinstance(unlock_forms, list):
                        for unlock in unlock_forms:
                            alias_form = _clean_form_name(_norm_text(unlock))
                            if alias_form and alias_form.lower() != "base":
                                aliases[(species_name.lower(), alias_form.lower())] = display_form

                    # Some dex entries identify forms by aspects only.
                    aspects = form.get("aspects")
                    if isinstance(aspects, list):
                        for aspect in aspects:
                            aspect_form = _clean_form_name(_norm_text(aspect))
                            if aspect_form and aspect_form.lower() != "base":
                                aliases[(species_name.lower(), aspect_form.lower())] = display_form

            if id_suffix_form and id_suffix_form.lower() != "base":
                canonical = canonical_forms[0] if canonical_forms else id_suffix_form
                aliases[(species_name.lower(), id_suffix_form.lower())] = canonical

    return aliases


def _collect_species_form_aspect_aliases(
    search_root: Path,
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
) -> Dict[Tuple[str, str], str]:
    aspect_candidates: Dict[Tuple[str, str], set[str]] = defaultdict(set)

    for fragment in ["/species/", "/species_additions/"]:
        for source_file, text in _iter_json_sources(search_root, fragment):
            payload = _read_json_text(text, source_file)
            if not payload:
                continue
            if _is_disabled_flag(payload.get("implemented")):
                continue

            species_raw = (
                payload.get("name")
                or payload.get("species")
                or payload.get("pokemon")
                or payload.get("target")
                or payload.get("speciesId")
            )
            species_name = _clean_species_name(_norm_text(species_raw))
            if not species_name:
                continue

            forms = payload.get("forms")
            if not isinstance(forms, list):
                continue

            for form in forms:
                if not isinstance(form, dict):
                    continue
                if _is_disabled_flag(form.get("implemented")):
                    continue
                raw_form_name = _norm_text(form.get("name") or form.get("id"))
                form_name = _canonical_form_name_for_species(species_name, raw_form_name, dex_form_aliases)
                if not form_name or form_name.lower() == "base":
                    continue
                aspects = form.get("aspects")
                if not isinstance(aspects, list):
                    continue
                for aspect in aspects:
                    aspect_norm = _norm_text(aspect).lower()
                    if not aspect_norm:
                        continue
                    aspect_candidates[(species_name.lower(), aspect_norm)].add(form_name)

    aspect_aliases: Dict[Tuple[str, str], str] = {}
    for key, forms in aspect_candidates.items():
        if len(forms) == 1:
            aspect_aliases[key] = next(iter(forms))
            continue
        non_mega = [form for form in forms if "mega" not in form.lower().split()]
        if len(non_mega) == 1:
            aspect_aliases[key] = non_mega[0]
    return aspect_aliases


def _collect_species_form_token_aliases(
    search_root: Path,
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
) -> Dict[Tuple[str, str], str]:
    token_candidates: Dict[Tuple[str, str], set[str]] = defaultdict(set)

    for fragment in ["/species/", "/species_additions/"]:
        for source_file, text in _iter_json_sources(search_root, fragment):
            payload = _read_json_text(text, source_file)
            if not payload:
                continue

            species_raw = (
                payload.get("name")
                or payload.get("species")
                or payload.get("pokemon")
                or payload.get("target")
                or payload.get("speciesId")
            )
            species_name = _clean_species_name(_norm_text(species_raw))
            if not species_name:
                continue

            forms = payload.get("forms")
            if not isinstance(forms, list):
                continue

            for form in forms:
                if not isinstance(form, dict):
                    continue
                raw_form_name = _norm_text(form.get("name") or form.get("id"))
                form_name = _canonical_form_name_for_species(species_name, raw_form_name, dex_form_aliases)
                if not form_name or form_name.lower() == "base":
                    continue

                form_tokens = [t for t in re.split(r"[^a-z0-9]+", form_name.lower()) if t]
                if not form_tokens:
                    continue

                # Single tokens and contiguous token tails (e.g. "combat", "paldea combat").
                candidates = set(form_tokens)
                for i in range(len(form_tokens)):
                    tail = " ".join(form_tokens[i:]).strip()
                    if tail:
                        candidates.add(tail)
                for token in candidates:
                    token_candidates[(species_name.lower(), token)].add(form_name)

    token_aliases: Dict[Tuple[str, str], str] = {}
    for key, forms in token_candidates.items():
        if len(forms) == 1:
            token_aliases[key] = next(iter(forms))
    return token_aliases


def _region_label_from_id(region_id: str, translations: Dict[str, str]) -> str:
    token = _norm_text(region_id)
    if not token:
        return ""
    key = f"cobblemon.ui.pokedex.region.{token}"
    translated = _translate_key(key, translations)
    if translated:
        return translated
    return " ".join(part.title() for part in re.split(r"[_\-]+", token) if part)


def _collect_pokedex_regions(
    search_root: Path,
    translations: Dict[str, str],
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    known_species_lookup: Optional[Dict[str, str]] = None,
) -> Dict[Tuple[str, str], Dict[str, str]]:
    ranked: Dict[Tuple[str, str], Tuple[int, str, str]] = {}

    for fragment in ["/dexes/", "/dex_additions/", "/pokedex/", "/pokedexes/", "/pokedex_additions/"]:
        for source_file, text in _iter_json_sources(search_root, fragment):
            payload = _read_json_text(text, source_file)
            if not payload:
                continue

            raw_id = _norm_text(
                payload.get("id")
                or payload.get("dexId")
                or payload.get("dex_id")
                or payload.get("pokedexId")
                or payload.get("pokedex_id")
                or payload.get("dex")
                or payload.get("pokedex")
            )
            if not raw_id:
                continue
            region_id = raw_id.split(":", 1)[1] if ":" in raw_id else raw_id
            region_id = _norm_text(region_id).lower()
            if not region_id:
                continue
            region_name = _region_label_from_id(region_id, translations)
            if not region_name:
                continue

            sort_raw = payload.get("sortOrder")
            try:
                sort_order = int(str(sort_raw).strip())
            except Exception:
                sort_order = 10**9

            entries = (
                payload.get("entries")
                or payload.get("addedEntries")
                or payload.get("added_entries")
                or payload.get("pokemon")
            )
            if isinstance(entries, str):
                entries = [entries]
            if not isinstance(entries, list):
                continue

            for item in entries:
                if isinstance(item, str):
                    entry_id = item
                elif isinstance(item, dict):
                    entry_id = _norm_text(item.get("id") or item.get("species") or item.get("pokemon"))
                else:
                    entry_id = ""
                if not entry_id:
                    continue

                species_id, form_name = _split_species_id_form_identifier(entry_id, dex_form_aliases)
                resolved_species_id = _resolve_known_species_id(species_id, known_species_lookup)
                if resolved_species_id:
                    species_id = resolved_species_id
                if not species_id:
                    continue

                key = _entry_key(species_id, form_name)
                best = ranked.get(key)
                candidate = (sort_order, region_id, region_name)
                if best is None or candidate < best:
                    ranked[key] = candidate

    out: Dict[Tuple[str, str], Dict[str, str]] = {}
    for key, (_, region_id, region_name) in ranked.items():
        out[key] = {"region_id": region_id, "region": region_name}
    return out


def _extract_abilities(raw: Any) -> Tuple[str, str, str]:
    ability_1 = ""
    ability_2 = ""
    hidden_ability = ""
    normal_abilities: List[str] = []

    def consume_ability(token: str) -> None:
        nonlocal hidden_ability
        text = _norm_text(token)
        if not text:
            return
        if text.lower().startswith("h:"):
            hidden = text[2:].strip()
            if hidden and not hidden_ability:
                hidden_ability = hidden
            return
        normal_abilities.append(text)

    if isinstance(raw, list):
        for item in raw:
            consume_ability(_norm_text(item))
    elif isinstance(raw, dict):
        consume_ability(_norm_text(raw.get("0") or raw.get("1") or raw.get("ability1")))
        consume_ability(_norm_text(raw.get("2") or raw.get("ability2")))
        consume_ability(_norm_text(raw.get("ability")))

        if not hidden_ability:
            hidden_ability = _norm_text(raw.get("H") or raw.get("hidden") or raw.get("hiddenAbility"))
        if not hidden_ability:
            hidden_vals = raw.get("hiddenAbilities")
            if isinstance(hidden_vals, list) and hidden_vals:
                hidden_ability = _norm_text(hidden_vals[0])

        normal_vals = raw.get("normal")
        if isinstance(normal_vals, list):
            for item in normal_vals:
                consume_ability(_norm_text(item))
    else:
        consume_ability(_norm_text(raw))

    if normal_abilities:
        ability_1 = normal_abilities[0]
    if len(normal_abilities) > 1:
        ability_2 = normal_abilities[1]

    return ability_1, ability_2, hidden_ability


def _declares_abilities(payload: Dict[str, Any]) -> bool:
    if "abilities" not in payload:
        return False
    ability_1, ability_2, hidden_ability = _extract_abilities(payload.get("abilities"))
    return bool(ability_1 or ability_2 or hidden_ability)


def _extract_types(payload: Dict[str, Any]) -> Tuple[str, str]:
    t1 = _norm_text(payload.get("primaryType") or payload.get("type1"))
    t2 = _norm_text(payload.get("secondaryType") or payload.get("type2"))
    types = payload.get("types")
    if isinstance(types, list):
        vals = [_norm_text(v) for v in types if _norm_text(v)]
        if vals and not t1:
            t1 = vals[0]
        if len(vals) > 1 and not t2:
            t2 = vals[1]
    return t1, t2


def _declares_types(payload: Dict[str, Any]) -> bool:
    for key in ["primaryType", "secondaryType", "type1", "type2", "types"]:
        if key in payload and not _is_effectively_empty(payload.get(key)):
            return True
    return False


def _extract_stat_value(stats: Dict[str, Any], candidate_norms: List[str]) -> str:
    normalized: Dict[str, Any] = {}
    for key, value in stats.items():
        nkey = re.sub(r"[^a-z0-9]", "", str(key).lower())
        normalized[nkey] = value

    for candidate in candidate_norms:
        value = normalized.get(candidate)
        if value is None:
            continue
        if isinstance(value, dict):
            for sub_key in ["base", "value", "stat", "amount"]:
                sub_val = value.get(sub_key)
                if sub_val is not None:
                    return _norm_text(sub_val)
            for sub_val in value.values():
                if isinstance(sub_val, (int, float, str)):
                    return _norm_text(sub_val)
            return ""
        return _norm_text(value)
    return ""


def _extract_stats(payload: Dict[str, Any]) -> Dict[str, str]:
    base_stats = payload.get("baseStats")
    if not isinstance(base_stats, dict):
        base_stats = payload.get("stats")
    if not isinstance(base_stats, dict):
        base_stats = {}

    return {
        "stat_hp": _extract_stat_value(base_stats, ["hp"]),
        "stat_attack": _extract_stat_value(base_stats, ["attack", "atk"]),
        "stat_defense": _extract_stat_value(base_stats, ["defense", "defence", "def"]),
        "stat_special_attack": _extract_stat_value(base_stats, ["specialattack", "spattack", "spa"]),
        "stat_special_defense": _extract_stat_value(base_stats, ["specialdefense", "specialdefence", "spdef", "spd"]),
        "stat_speed": _extract_stat_value(base_stats, ["speed", "spe"]),
    }


RIDE_STYLE_ORDER = {
    "land": 0,
    "liquid": 1,
    "air": 2,
}
RIDE_STYLE_ALIASES = {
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
RIDE_STYLE_META = {
    ("land", "standard"),
    ("land", "vehicle"),
    ("liquid", "boat"),
    ("liquid", "submarine"),
    ("liquid", "dolphin"),
    ("air", "bird"),
    ("air", "jet"),
    ("air", "hover"),
    ("air", "rocket"),
}


def _normalize_ride_category(value: Any) -> str:
    key = _norm_id(_norm_text(value))
    if key in {"land", "ground"}:
        return "land"
    if key in {"liquid", "liquids", "water", "waters"}:
        return "liquid"
    if key in {"air", "flying", "flight"}:
        return "air"
    return ""


def _normalize_ride_style(value: Any) -> str:
    return RIDE_STYLE_ALIASES.get(_norm_id(_norm_text(value)), "")


def _split_ride_behaviour_key(value: Any) -> Tuple[str, str]:
    text = _norm_text(value).lower().replace("\\", "/")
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
    style_text = _norm_text(style)
    parsed_category, parsed_style = _split_ride_behaviour_key(style_text)
    if parsed_style:
        if not category_key:
            category_key = parsed_category
        style_text = parsed_style
    style_key = _normalize_ride_style(style_text)
    if (category_key, style_key) in RIDE_STYLE_META:
        pairs.append((category_key, style_key))


def _collect_riding_pairs(riding: Any, pairs: List[Tuple[str, str]]) -> None:
    if not isinstance(riding, dict):
        if isinstance(riding, str):
            _append_ride_style_pair(pairs, "", riding)
        return

    behaviours = riding.get("behaviours")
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

    behaviour = riding.get("behaviour")
    if isinstance(behaviour, dict):
        _append_ride_style_pair(
            pairs,
            behaviour.get("category") or behaviour.get("terrain") or behaviour.get("type"),
            behaviour.get("key") or behaviour.get("style") or behaviour.get("rideStyle"),
        )
    elif isinstance(behaviour, str):
        _append_ride_style_pair(pairs, "", behaviour)

    key = riding.get("key")
    if key:
        _append_ride_style_pair(pairs, "", key)


def _ride_styles_json_from_payloads(
    raw_species_payloads: Iterable[str],
    raw_form_payloads: Iterable[str],
) -> str:
    pairs: List[Tuple[str, str]] = []
    for raw_payload in list(raw_species_payloads) + list(raw_form_payloads):
        if not raw_payload:
            continue
        try:
            payload = json.loads(raw_payload)
        except Exception:
            continue
        if isinstance(payload, dict):
            _collect_riding_pairs(payload.get("riding"), pairs)

    latest_by_category: Dict[str, str] = {}
    for category, style in pairs:
        latest_by_category[category] = style
    items = [
        {"category": category, "style": style}
        for category, style in latest_by_category.items()
        if (category, style) in RIDE_STYLE_META
    ]
    items.sort(key=lambda item: RIDE_STYLE_ORDER.get(item["category"], 99))
    return _json_dumps(items)


def _ride_seats_from_payloads(
    raw_species_payloads: Iterable[str], raw_form_payloads: Iterable[str],
) -> int | str:
    count: int | str = ""
    for raw_payload in list(raw_species_payloads) + list(raw_form_payloads):
        try:
            payload = json.loads(raw_payload)
        except (ValueError, TypeError):
            continue
        riding = payload.get("riding") if isinstance(payload, dict) else None
        if isinstance(riding, dict) and isinstance(riding.get("seats"), list):
            count = len(riding["seats"])
    return count


def _measurement_from_payloads(
    raw_species_payloads: Iterable[str], raw_form_payloads: Iterable[str], field: str,
) -> str:
    """Read species measurements, with form values taking precedence.

    Keep Cobblemon's native units: decimeters for height, hectograms for weight.
    """
    measurement = ""
    for raw_payload in list(raw_species_payloads) + list(raw_form_payloads):
        try:
            payload = json.loads(raw_payload)
            value = payload.get(field) if isinstance(payload, dict) else None
            if isinstance(value, bool) or value is None:
                continue
            numeric = float(value)
        except (ValueError, TypeError, OverflowError):
            continue
        if math.isfinite(numeric) and numeric > 0:
            measurement = _norm_text(value)
    return measurement


def _extract_string_list(value: Any) -> List[str]:
    out: List[str] = []
    if isinstance(value, str):
        text = _norm_text(value)
        if text:
            out.append(text)
    elif isinstance(value, list):
        for item in value:
            out.extend(_extract_string_list(item))
    elif isinstance(value, dict):
        for item in value.values():
            out.extend(_extract_string_list(item))
    return out


def _categorize_move_method(method_key: str) -> str:
    key = method_key.lower()
    if key.isdigit() or "level" in key or "lvl" in key:
        return "moves_level"
    if "tm" in key or "tr" in key or "machine" in key:
        return "moves_tm"
    if "egg" in key:
        return "moves_egg"
    if "tutor" in key:
        return "moves_tutor"
    return "moves_other"


def _extract_move_name(value: Any) -> str:
    if isinstance(value, str):
        return _norm_text(value)
    if isinstance(value, dict):
        for key in ["move", "moves", "name", "template", "id"]:
            candidate = _norm_text(value.get(key))
            if candidate:
                return candidate
    return ""


def _extract_move_name_list(value: Any) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()

    def add(move: Any) -> None:
        move_name = _norm_text(move)
        if not move_name:
            return
        key = move_name.lower()
        if key in seen:
            return
        seen.add(key)
        out.append(move_name)

    def visit(item: Any) -> None:
        if item is None:
            return
        if isinstance(item, str):
            add(item)
            return
        if isinstance(item, list):
            for child in item:
                visit(child)
            return
        if isinstance(item, dict):
            for move_key in ["move", "name", "template", "id"]:
                move_name = _norm_text(item.get(move_key))
                if move_name:
                    add(move_name)
                    return
            moves_value = item.get("moves")
            if isinstance(moves_value, str):
                add(moves_value)
                return
            for child_key in ["learnableMoves", "learnable_moves", "moves", "movePool", "learnset"]:
                if child_key in item:
                    visit(item.get(child_key))

    visit(value)
    return out


def _add_move(
    groups: Dict[str, List[Dict[str, str]]],
    bucket: str,
    name: str,
    level: str = "",
    method: str = "",
) -> None:
    move_name = _norm_text(name)
    if not move_name:
        return
    row = {"move": move_name, "level": _norm_text(level)}
    method_text = _norm_text(method)
    if method_text:
        row["method"] = method_text
    groups[bucket].append(row)


def _collect_moves(
    value: Any,
    groups: Dict[str, List[Dict[str, str]]],
    bucket_hint: str = "moves_other",
    level_hint: str = "",
) -> None:
    if value is None:
        return

    if isinstance(value, str):
        text = _norm_text(value)
        if text:
            # Handle prefixed forms like "tm:psychic", "egg:barrier", "tutor:roleplay", "level:teleport".
            if ":" in text:
                prefix, move_name = text.split(":", 1)
                prefix = _norm_text(prefix)
                candidate_bucket = _categorize_move_method(prefix)
                move_clean = _norm_text(move_name)
                if move_clean and candidate_bucket == "moves_level" and prefix.isdigit():
                    _add_move(groups, "moves_level", move_clean, prefix)
                    return
                if move_clean and candidate_bucket != "moves_other":
                    _add_move(groups, candidate_bucket, move_clean, level_hint if candidate_bucket == "moves_level" else "")
                    return
            _add_move(groups, bucket_hint, text, level_hint if bucket_hint == "moves_level" else "")
        return

    if isinstance(value, list):
        for item in value:
            _collect_moves(item, groups, bucket_hint, level_hint)
        return

    if isinstance(value, dict):
        # Structured move object
        if any(k in value for k in ["move", "moves", "name", "template", "id"]):
            method_text = _norm_text(
                value.get("method")
                or value.get("source")
                or value.get("learnMethod")
                or value.get("learn_method")
                or value.get("type")
            )
            if not method_text:
                if value.get("level") is not None or value.get("lvl") is not None:
                    method_text = "level"
                elif value.get("tm") is not None or value.get("tr") is not None:
                    method_text = "tm"
                elif value.get("egg") is not None:
                    method_text = "egg"
                elif value.get("tutor") is not None:
                    method_text = "tutor"
            bucket = _categorize_move_method(method_text) if method_text else bucket_hint
            move_name = _extract_move_name(value)
            level_value = _norm_text(
                value.get("level")
                or value.get("lvl")
                or value.get("learnLevel")
                or value.get("learn_level")
                or value.get("minLevel")
                or ""
            )
            if move_name:
                _add_move(
                    groups,
                    bucket,
                    move_name,
                    level_value if bucket == "moves_level" else (level_hint if bucket == "moves_level" else ""),
                )

            for child_key in ["moves", "movePool", "learnset"]:
                if child_key in value:
                    _collect_moves(
                        value.get(child_key),
                        groups,
                        bucket,
                        level_value if bucket == "moves_level" else level_hint,
                    )
            return

        # Map-like structures: method->list or level->list
        for method_key, method_val in value.items():
            method_key_text = _norm_text(method_key)
            bucket = _categorize_move_method(method_key_text)
            next_level_hint = level_hint
            if bucket == "moves_level" and method_key_text.isdigit():
                next_level_hint = method_key_text
            _collect_moves(method_val, groups, bucket, next_level_hint)
        return


def _dedupe_sort_move_items(bucket: str, values: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    seen = set()
    out: List[Dict[str, str]] = []
    for item in values:
        move = _norm_text(item.get("move"))
        if not move:
            continue
        level = _norm_text(item.get("level"))
        method = _norm_text(item.get("method") or item.get("learn_method") or item.get("learnMethod"))
        key = (move.lower(), level, method.lower())
        if key in seen:
            continue
        seen.add(key)
        row = {"move": move, "level": level}
        if method:
            row["method"] = method
        out.append(row)
    if bucket == "moves_level":
        def level_sort_key(item: Dict[str, str]) -> Tuple[int, str]:
            level = item.get("level", "")
            if level.isdigit():
                return (int(level), item.get("move", "").lower())
            return (10**9, item.get("move", "").lower())

        out.sort(key=level_sort_key)
    else:
        out.sort(key=lambda item: (item.get("move", "").lower(), item.get("method", "").lower()))
    return out


def _moves_list_to_text(items: List[Dict[str, str]], include_level: bool = False) -> str:
    parts = []
    for item in items:
        if include_level and item.get("level"):
            parts.append(f"Lv {item['level']} - {item['move']}")
        else:
            parts.append(item["move"])
    return "; ".join(parts)


def _format_moves_grouped(groups: Dict[str, List[Dict[str, Any]]]) -> Dict[str, str]:
    level_list = _dedupe_sort_move_items("moves_level", groups.get("moves_level", []))
    tm_list = _dedupe_sort_move_items("moves_tm", groups.get("moves_tm", []))
    egg_list = _dedupe_sort_move_items("moves_egg", groups.get("moves_egg", []))
    tutor_list = _dedupe_sort_move_items("moves_tutor", groups.get("moves_tutor", []))
    other_list = _dedupe_sort_move_items("moves_other", groups.get("moves_other", []))

    all_move_names = [x["move"] for x in level_list + tm_list + egg_list + tutor_list + other_list]
    return {
        "moves": _join_sorted(all_move_names),
        "moves_level": _moves_list_to_text(level_list, include_level=True),
        "moves_tm": _moves_list_to_text(tm_list),
        "moves_egg": _moves_list_to_text(egg_list),
        "moves_tutor": _moves_list_to_text(tutor_list),
        "moves_other": _moves_list_to_text(other_list),
        "moves_level_json": _json_dumps(level_list),
        "moves_tm_json": _json_dumps(tm_list),
        "moves_egg_json": _json_dumps(egg_list),
        "moves_tutor_json": _json_dumps(tutor_list),
        "moves_other_json": _json_dumps(other_list),
    }


def _extract_moves_grouped(payload: Dict[str, Any]) -> Dict[str, str]:
    fields = ("levelUpMoves", "tmMoves", "trMoves", "machineMoves", "eggMoves", "tutorMoves", "moves", "learnset", "moveset")
    raw = _json_dumps({key: payload[key] for key in fields if key in payload})
    return dict(_cached_extracted_moves(raw))


@functools.lru_cache(maxsize=4096)
def _cached_extracted_moves(raw: str) -> Dict[str, str]:
    payload = json.loads(raw)
    groups: Dict[str, List[Dict[str, str]]] = {
        "moves_level": [],
        "moves_tm": [],
        "moves_egg": [],
        "moves_tutor": [],
        "moves_other": [],
    }

    explicit_keys = {
        "levelUpMoves": "moves_level",
        "tmMoves": "moves_tm",
        "trMoves": "moves_tm",
        "machineMoves": "moves_tm",
        "eggMoves": "moves_egg",
        "tutorMoves": "moves_tutor",
    }
    for key, target in explicit_keys.items():
        if key in payload:
            _collect_moves(payload.get(key), groups, target)

    for aggregate_key in ["moves", "learnset", "moveset"]:
        raw = payload.get(aggregate_key)
        _collect_moves(raw, groups, "moves_other")

    return _format_moves_grouped(groups)


def _looks_like_translation_key(text: str) -> bool:
    return "." in text and " " not in text


def _clean_possible_translation_key(text: str) -> str:
    value = _norm_text(text)
    if not value:
        return ""
    # Strip common wrappers from serialized list/string representations.
    value = value.strip("[](){}")
    value = value.strip("'\"")
    return value


def _extract_description(payload: Dict[str, Any], translations: Dict[str, str]) -> Tuple[str, str]:
    raw = (
        payload.get("pokedexEntry")
        or payload.get("pokedexEntryKey")
        or payload.get("pokedexKey")
        or payload.get("pokedex_key")
        or payload.get("pokedexTranslationKey")
        or payload.get("pokedex")
        or payload.get("description")
        or payload.get("dexEntry")
    )

    desc_key = ""
    desc_text = ""

    if isinstance(raw, dict):
        key_candidate = _norm_text(raw.get("key") or raw.get("translationKey") or raw.get("id"))
        text_candidate = _norm_text(raw.get("text") or raw.get("value") or raw.get("en_us"))
        if key_candidate:
            desc_key = key_candidate
        if text_candidate:
            desc_text = text_candidate
    elif isinstance(raw, list):
        for item in raw:
            cleaned = _clean_possible_translation_key(_norm_text(item))
            if cleaned and _looks_like_translation_key(cleaned):
                desc_key = cleaned
                break
        if not desc_key:
            desc_text = _norm_text(raw[0]) if raw else ""
    else:
        raw_text = _clean_possible_translation_key(_norm_text(raw))
        if raw_text:
            if _looks_like_translation_key(raw_text):
                desc_key = raw_text
            else:
                desc_text = raw_text

    translated = _translate_key(desc_key, translations)
    if translated:
        return translated, desc_key
    if desc_text:
        translated_text = _translate_key(desc_text, translations)
        if translated_text:
            return translated_text, desc_text
        return desc_text, desc_key
    if desc_key:
        return desc_key, desc_key
    return "", ""


def _humanize_evolution_label(value: str) -> str:
    text = _norm_text(value)
    if not text:
        return ""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    text = text.replace("_", " ").replace("-", " ")
    return " ".join(part.capitalize() for part in text.split())


def _translate_item_context(value: str, translations: Dict[str, str]) -> str:
    raw = _norm_text(value)
    if not raw:
        return ""
    token = raw
    if token.startswith("#"):
        token = token[1:]
    if ":" in token:
        namespace, path = token.split(":", 1)
    else:
        namespace, path = "minecraft", token
    path_dot = path.replace("/", ".")
    key_candidates = [
        f"item.{namespace}.{path_dot}",
        f"block.{namespace}.{path_dot}",
        f"{namespace}.item.{path_dot}",
        f"{namespace}.block.{path_dot}",
    ]
    for key in key_candidates:
        translated = _translate_key(key, translations)
        if translated:
            return translated
    return ""


def _translate_advancement(value: str, translations: Dict[str, str]) -> Tuple[str, str]:
    raw = _norm_text(value)
    if not raw:
        return ("", "")
    token = raw
    if token.startswith("advancements."):
        base = token
        title_candidates = [f"{base}.title", base]
        desc_candidates = [f"{base}.description", f"{base}.desc"]
    else:
        if ":" in token:
            namespace, path = token.split(":", 1)
        else:
            namespace, path = "minecraft", token
        path_dot = path.replace("/", ".")
        title_candidates = [
            f"advancements.{namespace}.{path_dot}.title",
            f"advancements.{namespace}.{path_dot}",
            f"advancements.{path_dot}.title",
            f"advancements.{path_dot}",
        ]
        desc_candidates = [
            f"advancements.{namespace}.{path_dot}.description",
            f"advancements.{namespace}.{path_dot}.desc",
            f"advancements.{path_dot}.description",
            f"advancements.{path_dot}.desc",
        ]

    title = ""
    for key in title_candidates:
        title = _translate_key(key, translations)
        if title:
            break
    desc = ""
    for key in desc_candidates:
        desc = _translate_key(key, translations)
        if desc:
            break
    return (title, desc)


def _normalize_evolution_requirements(evo: Dict[str, Any], translations: Dict[str, str]) -> List[Dict[str, Any]]:
    candidates = evo.get("requirements")
    if candidates is None:
        candidates = evo.get("conditions")
    if candidates is None:
        candidates = evo.get("methods")
    if candidates is None:
        candidates = evo.get("method")
    if candidates is None:
        candidates = []

    if isinstance(candidates, dict):
        candidates = [candidates]
    elif not isinstance(candidates, list):
        if _norm_text(candidates):
            candidates = [{"variant": "requirement", "value": _norm_text(candidates)}]
        else:
            candidates = []

    out: List[Dict[str, Any]] = []
    for item in candidates:
        if isinstance(item, dict):
            req = dict(item)
            for key, value in list(req.items()):
                value_text = _norm_text(value)
                if not value_text:
                    continue
                if key == "requiredContext":
                    display = _translate_item_context(value_text, translations)
                    if display:
                        req[f"__display_{key}"] = display
                elif key == "requiredAdvancement":
                    title, desc = _translate_advancement(value_text, translations)
                    if title:
                        req[f"__display_{key}"] = title
                    if desc:
                        req[f"__tooltip_{key}"] = desc
            out.append(req)
        else:
            text = _norm_text(item)
            if text:
                out.append({"variant": "requirement", "value": text})

    def _decorate_requirement_value(req: Dict[str, Any], key: str, value_text: str) -> None:
        if not value_text:
            return
        if key == "requiredContext":
            display = _translate_item_context(value_text, translations)
            if display:
                req[f"__display_{key}"] = display
        elif key == "requiredAdvancement":
            title, desc = _translate_advancement(value_text, translations)
            if title:
                req[f"__display_{key}"] = title
            if desc:
                req[f"__tooltip_{key}"] = desc

    for key in ["requiredContext", "requiredAdvancement"]:
        top_level_value = _norm_text(evo.get(key))
        if not top_level_value:
            continue
        has_key = False
        for req in out:
            if _norm_text(req.get(key)):
                has_key = True
                break
        if has_key:
            continue
        if out:
            req = out[0]
        else:
            req = {
                "variant": _norm_text(evo.get("variant") or evo.get("type") or evo.get("method")) or "requirement",
            }
            out.append(req)
        req[key] = evo[key]
        _decorate_requirement_value(req, key, top_level_value)

    return out


def _pick_evolution_method_label(
    evo: Dict[str, Any],
    requirements: List[Dict[str, Any]],
    translations: Dict[str, str],
) -> str:
    direct = _norm_text(evo.get("variant") or evo.get("type") or evo.get("method"))
    if direct:
        base = _humanize_evolution_label(direct)
    else:
        requirement_variants = []
        for req in requirements:
            variant = _norm_text(req.get("variant") or req.get("type") or req.get("method"))
            if variant and variant not in requirement_variants:
                requirement_variants.append(variant)
        if len(requirement_variants) == 1:
            base = _humanize_evolution_label(requirement_variants[0])
        elif len(requirement_variants) > 1:
            base = "Composite"
        else:
            base = "Evolution"

    if not base:
        base = "Evolution"
    return base


def _summarize_evolution_requirements(requirements: List[Dict[str, Any]]) -> str:
    chunks: List[str] = []
    for req in requirements:
        label = _humanize_evolution_label(_norm_text(req.get("variant") or req.get("type") or req.get("method")))
        details: List[str] = []
        for key, value in req.items():
            if key in {"id", "variant", "type", "method"} or key.startswith("__"):
                continue
            display_value = _norm_text(req.get(f"__display_{key}"))
            if display_value:
                detail_value = display_value
            elif isinstance(value, list):
                detail_value = ", ".join(_norm_text(v) for v in value if _norm_text(v))
            elif isinstance(value, dict):
                detail_value = ", ".join(f"{k}: {_norm_text(v)}" for k, v in value.items() if _norm_text(v))
            else:
                detail_value = _norm_text(value)
            if detail_value:
                details.append(f"{key}={detail_value}")
        if label and details:
            chunks.append(f"{label} ({', '.join(details)})")
        elif label:
            chunks.append(label)
        elif details:
            chunks.append(", ".join(details))
    return "; ".join(chunks)


def _extract_evolutions(
    payload: Dict[str, Any],
    translations: Dict[str, str],
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    species_form_aspect_aliases: Optional[Dict[Tuple[str, str], str]] = None,
) -> List[Dict[str, Any]]:
    evo_list = payload.get("evolutions")
    if not isinstance(evo_list, list):
        evo_list = payload.get("evolution")
    if not isinstance(evo_list, list):
        return []

    out: List[Dict[str, Any]] = []
    for evo in evo_list:
        if not isinstance(evo, dict):
            continue

        target_species = ""
        target_species_id = ""
        target_form = "Base"
        target_raw = evo.get("result") or evo.get("species") or evo.get("pokemon") or evo.get("target")
        if isinstance(target_raw, dict):
            target_species_raw = _norm_text(target_raw.get("species") or target_raw.get("pokemon") or target_raw.get("name"))
            target_species = _clean_species_name(target_species_raw)
            target_species_id = _species_id(target_species_raw)
            target_form = _canonical_form_name_for_species(
                target_species,
                _norm_text(target_raw.get("form")),
                dex_form_aliases,
            )
        else:
            target_species, target_form = _split_species_form_identifier(_norm_text(target_raw), dex_form_aliases)
            target_species_id = _species_id(target_species)
        if target_species and target_form:
            aspect_key = (target_species.lower(), target_form.lower())
            if species_form_aspect_aliases and aspect_key in species_form_aspect_aliases:
                target_form = species_form_aspect_aliases[aspect_key]

        requirements = with_blood_stone_event_requirement(_normalize_evolution_requirements(evo, translations))
        method_text = _pick_evolution_method_label(evo, requirements, translations)
        evolution_id = _norm_text(evo.get("id"))
        learnable_moves = _extract_move_name_list(evo.get("learnableMoves") or evo.get("learnable_moves"))

        row: Dict[str, Any] = {
            "target_species_id": target_species_id,
            "target_species_name": target_species,
            "target_form_name": target_form if target_form else "Base",
            "method": method_text,
            "requirements": requirements,
        }
        if evolution_id:
            row["evolution_id"] = evolution_id
        if learnable_moves:
            row["learnable_moves"] = learnable_moves
        if isinstance(target_raw, str) and "=" in target_raw:
            row["target_query"] = target_raw
        out.append(row)
    return out


def _evolutions_to_text(evolutions: List[Dict[str, Any]]) -> str:
    parts = []
    for evo in evolutions:
        target_species = evo.get("target_species_name", "")
        target_form = evo.get("target_form_name", "Base")
        method = _norm_text(evo.get("method"))
        target_label = target_species if target_form.lower() == "base" else f"{target_species} ({target_form})"
        req_text = _summarize_evolution_requirements(evo.get("requirements", []))
        if method and req_text:
            parts.append(f"{target_label}: {method} [{req_text}]")
        elif method:
            parts.append(f"{target_label}: {method}")
        elif req_text:
            parts.append(f"{target_label}: {req_text}")
        else:
            parts.append(target_label)
    return _join_sorted(parts)


EVOLUTION_MOVE_METHOD = "By Evolution"


def _evolution_learnable_move_targets(evolutions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    targets: List[Dict[str, Any]] = []
    for evo in evolutions:
        moves = _extract_move_name_list(evo.get("learnable_moves") or evo.get("learnableMoves"))
        target_species_id = _norm_text(evo.get("target_species_id"))
        target_species = _norm_text(evo.get("target_species_name"))
        target_form = _norm_text(evo.get("target_form_name") or "Base") or "Base"
        if not (target_species_id or target_species) or not moves:
            continue
        targets.append(
            {
                "target_species_id": target_species_id or _species_id(target_species),
                "target_species_name": target_species,
                "target_form_name": target_form,
                "moves": moves,
            }
        )
    return targets


def _append_other_moves_to_row(row: Dict[str, Any], moves: List[Dict[str, str]]) -> None:
    if not moves:
        return
    groups: Dict[str, List[Dict[str, Any]]] = {
        "moves_level": _load_json_dict_list(row.get("moves_level_json", "[]")),
        "moves_tm": _load_json_dict_list(row.get("moves_tm_json", "[]")),
        "moves_egg": _load_json_dict_list(row.get("moves_egg_json", "[]")),
        "moves_tutor": _load_json_dict_list(row.get("moves_tutor_json", "[]")),
        "moves_other": _load_json_dict_list(row.get("moves_other_json", "[]")),
    }
    groups["moves_other"].extend(moves)
    row.update(_format_moves_grouped(groups))


def _apply_evolution_learnable_moves(merged: Dict[Tuple[str, str], Dict[str, Any]]) -> None:
    moves_by_target: Dict[Tuple[str, str], List[Dict[str, str]]] = defaultdict(list)
    for row in merged.values():
        for target in row.get("_evolution_learnable_move_targets", []):
            if not isinstance(target, dict):
                continue
            target_species_id = _norm_text(target.get("target_species_id")) or _species_id(target.get("target_species_name"))
            target_form = _norm_text(target.get("target_form_name") or "Base") or "Base"
            if not target_species_id:
                continue
            target_key = _entry_key(target_species_id, target_form)
            for move in _extract_move_name_list(target.get("moves")):
                moves_by_target[target_key].append(
                    {
                        "move": move,
                        "level": "",
                        "method": EVOLUTION_MOVE_METHOD,
                    }
                )

    for target_key, moves in moves_by_target.items():
        target_row = merged.get(target_key)
        if not target_row:
            continue
        _append_other_moves_to_row(target_row, moves)


def _guess_description_translation(
    species_name: str,
    form_name: str,
    translations: Dict[str, str],
) -> Tuple[str, str]:
    species_token = species_name.lower().replace(" ", "_")
    form_token = form_name.lower().replace(" ", "_")
    form_tokens = [form_token] if form_token else []
    form_token_aliases = {
        "alola": ["alolan"],
        "galar": ["galarian"],
        "hisui": ["hisuian"],
        "paldea": ["paldean"],
        "poukari": ["poukarian"],
    }
    for alias in form_token_aliases.get(form_token, []):
        if alias not in form_tokens:
            form_tokens.append(alias)

    candidates = [
        f"cobblemon.species.{species_token}.desc",
        f"cobblemon.species.{species_token}.description",
        f"pokemon.{species_token}.desc",
        f"pokemon.{species_token}.description",
    ]
    if form_token and form_token != "base":
        prefixed: List[str] = []
        for token in form_tokens:
            prefixed.extend(
                [
                    f"cobblemon.species.{species_token}.{token}.desc",
                    f"cobblemon.species.{species_token}.{token}.description",
                    f"pokemon.{species_token}.{token}.desc",
                    f"pokemon.{species_token}.{token}.description",
                ]
            )
        candidates = prefixed + candidates

    for key in candidates:
        translated = _translate_key(key, translations)
        if translated:
            return translated, key
    return "", ""


def _extract_form_aliases(form_payload: Dict[str, Any], canonical_form_name: str) -> List[str]:
    aliases: set[str] = set()
    canonical_key = _clean_form_name(canonical_form_name).lower()

    def add_alias(raw: Any) -> None:
        text = _norm_text(raw)
        if not text:
            return
        aliases.add(text)
        if "=" in text:
            lhs, rhs = text.split("=", 1)
            lhs = _norm_text(lhs)
            rhs = _norm_text(rhs)
            if rhs:
                aliases.add(rhs)
            if lhs and rhs:
                aliases.add(f"{lhs} {rhs}")
        cleaned = _clean_form_name(text)
        if cleaned and cleaned.lower() != "base":
            aliases.add(cleaned)

    for key in ["name", "id", "displayForm", "form"]:
        add_alias(form_payload.get(key))

    for key in ["aspects", "unlockForms", "unlock_forms", "neededAspects", "requiredAspects"]:
        value = form_payload.get(key)
        if isinstance(value, list):
            for item in value:
                add_alias(item)
        else:
            add_alias(value)

    out: List[str] = []
    seen_norm: set[str] = set()
    for alias in sorted(aliases):
        alias_clean = _clean_form_name(alias)
        alias_key = alias_clean.lower() if alias_clean else _norm_text(alias).lower()
        if not alias_key or alias_key == "base" or alias_key == canonical_key:
            continue
        if alias_key in seen_norm:
            continue
        seen_norm.add(alias_key)
        out.append(alias)
    return out


def _merge_form_alias_values(
    existing_aliases: Iterable[str],
    incoming_aliases: Iterable[str],
    canonical_form_name: str,
) -> List[str]:
    aliases: set[str] = set()
    canonical_key = _clean_form_name(canonical_form_name).lower()

    def add_alias(raw: Any) -> None:
        text = _norm_text(raw)
        if not text:
            return
        aliases.add(text)
        if "=" in text:
            lhs, rhs = text.split("=", 1)
            lhs = _norm_text(lhs)
            rhs = _norm_text(rhs)
            if rhs:
                aliases.add(rhs)
            if lhs and rhs:
                aliases.add(f"{lhs} {rhs}")
        cleaned = _clean_form_name(text)
        if cleaned and cleaned.lower() != "base":
            aliases.add(cleaned)

    for alias in existing_aliases:
        add_alias(alias)
    for alias in incoming_aliases:
        add_alias(alias)

    out: List[str] = []
    seen_norm: set[str] = set()
    for alias in sorted(aliases):
        alias_clean = _clean_form_name(alias)
        alias_key = alias_clean.lower() if alias_clean else _norm_text(alias).lower()
        if not alias_key or alias_key == "base" or alias_key == canonical_key:
            continue
        if alias_key in seen_norm:
            continue
        seen_norm.add(alias_key)
        out.append(alias)
    return out


def _merge_form_aliases_json(existing_json: Any, incoming_aliases: Iterable[str], canonical_form_name: str) -> str:
    existing_aliases = _parse_json_string_list(existing_json)
    merged_aliases = _merge_form_alias_values(existing_aliases, incoming_aliases, canonical_form_name)
    return _json_dumps(merged_aliases)


def _normalize_resolver_token(raw: Any) -> str:
    token = _norm_text(raw).lower()
    if not token:
        return ""
    if ":" in token:
        token = token.split(":", 1)[1]
    token = token.replace("\\", "/")
    if "/" in token:
        token = token.rsplit("/", 1)[-1]
    for suffix in [".geo.json", ".geo", ".gltf", ".glb", ".json"]:
        if token.endswith(suffix):
            token = token[: -len(suffix)]
            break
    token = token.strip(" _-")
    return token


def _resolver_file_stem(source_file: str) -> str:
    source = source_file.replace("\\", "/")
    tail = source.split("!/", 1)[1] if "!/" in source else source
    filename = tail.rsplit("/", 1)[-1]
    stem = filename.rsplit(".", 1)[0]
    stem = re.sub(r"^\d+[_-]+", "", stem)
    return stem


def _extract_formish_aliases_from_token(species_name: str, raw_token: str) -> List[str]:
    token = _normalize_resolver_token(raw_token)
    if not token:
        return []

    candidates: set[str] = set()

    def add_candidate(value: str) -> None:
        norm = _norm_text(value).lower().strip(" _-")
        if not norm:
            return
        norm = re.sub(r"[_\-]+", " ", norm)
        norm = " ".join(norm.split())
        if not norm:
            return
        species_norm = _species_token(species_name)
        if norm == species_norm:
            return
        candidates.add(norm)

    species_norm = re.sub(r"[^a-z0-9]+", "_", _species_token(species_name)).strip("_")
    token_norm = re.sub(r"[^a-z0-9]+", "_", token).strip("_")
    species_compact = _species_token_compact(species_name)
    token_compact = re.sub(r"[^a-z0-9]", "", token_norm)
    has_species_affix = False
    if species_norm:
        if token_norm == species_norm:
            has_species_affix = True
        elif token_norm.startswith(f"{species_norm}_") or token_norm.endswith(f"_{species_norm}"):
            has_species_affix = True
    if species_compact and token_compact:
        if token_compact.startswith(species_compact) or token_compact.endswith(species_compact):
            has_species_affix = True
    if not has_species_affix:
        add_candidate(token_norm)

    if species_norm and token_norm.startswith(f"{species_norm}_"):
        add_candidate(token_norm[len(species_norm) + 1 :])
    if species_norm and token_norm.endswith(f"_{species_norm}"):
        add_candidate(token_norm[: -(len(species_norm) + 1)])

    has_separator = bool(re.search(r"[_\-]", token))
    if not has_separator:
        token_compact_raw = re.sub(r"[^a-z0-9]", "", token)
        if species_compact and token_compact_raw.startswith(species_compact):
            add_candidate(token_compact_raw[len(species_compact) :])
        if species_compact and token_compact_raw.endswith(species_compact):
            add_candidate(token_compact_raw[: -len(species_compact)])

    return sorted(candidates)


def _resolver_value_candidates(raw_value: str) -> List[str]:
    token = _normalize_resolver_token(raw_value)
    if not token:
        return []
    token = token.strip(" _-")
    if not token:
        return []

    candidates: set[str] = set()

    def add_candidate(value: str) -> None:
        norm = _norm_text(value).lower().strip()
        if not norm:
            return
        candidates.add(norm)
        tokens = [t for t in re.split(r"[^a-z0-9]+", norm) if t]
        if tokens:
            for i in range(len(tokens)):
                candidates.add(" ".join(tokens[i:]))
            for piece in tokens:
                candidates.add(piece)
        if "=" in norm:
            lhs, rhs = norm.split("=", 1)
            lhs = _norm_text(lhs).lower()
            rhs = _norm_text(rhs).lower()
            if rhs:
                candidates.add(rhs)
            if lhs and rhs:
                candidates.add(f"{lhs} {rhs}")

    add_candidate(token)
    add_candidate(token.replace("_", " "))
    add_candidate(token.replace("-", " "))
    add_candidate(token.replace("_", "-"))
    add_candidate(token.replace("-", "_"))

    return sorted(candidates)


def _resolver_form_candidates_for_value(
    species_name: str,
    raw_value: str,
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    species_form_aspect_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    species_form_token_aliases: Optional[Dict[Tuple[str, str], str]] = None,
) -> set[str]:
    species_key = species_name.lower()
    matches: set[str] = set()

    for candidate in _resolver_value_candidates(raw_value):
        if species_form_aspect_aliases:
            mapped = species_form_aspect_aliases.get((species_key, candidate))
            if mapped:
                matches.add(mapped)
        if species_form_token_aliases:
            mapped = species_form_token_aliases.get((species_key, candidate))
            if mapped:
                matches.add(mapped)
        if dex_form_aliases and "=" not in candidate:
            cleaned = _clean_form_name(candidate)
            mapped = dex_form_aliases.get((species_key, cleaned.lower()))
            if mapped and mapped.lower() != "base":
                matches.add(mapped)

    return matches


def _collect_species_form_aspect_set_aliases(
    search_root: Path,
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
) -> Dict[str, List[Tuple[frozenset[str], str]]]:
    candidates: Dict[Tuple[str, Tuple[str, ...]], set[str]] = defaultdict(set)

    for fragment in ["/species/", "/species_additions/"]:
        for source_file, text in _iter_json_sources(search_root, fragment):
            payload = _read_json_text(text, source_file)
            if not payload:
                continue

            species_raw = (
                payload.get("name")
                or payload.get("species")
                or payload.get("pokemon")
                or payload.get("target")
                or payload.get("speciesId")
            )
            species_name = _clean_species_name(_norm_text(species_raw))
            if not species_name:
                continue

            forms = payload.get("forms")
            if not isinstance(forms, list):
                continue

            for form in forms:
                if not isinstance(form, dict):
                    continue
                raw_form_name = _norm_text(form.get("name") or form.get("id"))
                form_name = _canonical_form_name_for_species(species_name, raw_form_name, dex_form_aliases)
                if not form_name or form_name.lower() == "base":
                    continue
                aspects = form.get("aspects")
                if not isinstance(aspects, list):
                    continue
                normalized_aspects = sorted(
                    {
                        _norm_text(aspect).lower()
                        for aspect in aspects
                        if _norm_text(aspect).lower() and _norm_text(aspect).lower() != "shiny"
                    }
                )
                if not normalized_aspects:
                    continue
                key = (species_name.lower(), tuple(normalized_aspects))
                candidates[key].add(form_name)

    out: Dict[str, List[Tuple[frozenset[str], str]]] = defaultdict(list)
    for (species_key, aspect_tuple), forms in candidates.items():
        if len(forms) != 1:
            continue
        out[species_key].append((frozenset(aspect_tuple), next(iter(forms))))
    return out


def _resolve_form_from_aspect_set(
    species_name: str,
    aspect_values: Iterable[str],
    species_form_aspect_set_aliases: Optional[Dict[str, List[Tuple[frozenset[str], str]]]] = None,
) -> str:
    if not species_form_aspect_set_aliases:
        return ""

    species_key = species_name.lower()
    options = species_form_aspect_set_aliases.get(species_key, [])
    if not options:
        return ""

    aspect_set = frozenset(
        _norm_text(value).lower()
        for value in aspect_values
        if _norm_text(value).lower() and _norm_text(value).lower() != "shiny"
    )
    if not aspect_set:
        return ""

    exact = sorted({form for req_set, form in options if req_set == aspect_set})
    if len(exact) == 1:
        return exact[0]

    subset_matches = [(len(req_set), form) for req_set, form in options if req_set and req_set.issubset(aspect_set)]
    if not subset_matches:
        return ""
    max_len = max(length for length, _ in subset_matches)
    best_forms = sorted({form for length, form in subset_matches if length == max_len})
    if len(best_forms) == 1:
        return best_forms[0]
    non_mega = [form for form in best_forms if "mega" not in form.lower().split()]
    if len(non_mega) == 1:
        return non_mega[0]
    return ""


def _collect_bedrock_resolver_form_aliases(
    search_root: Path,
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    species_form_aspect_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    species_form_token_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    species_form_aspect_set_aliases: Optional[Dict[str, List[Tuple[frozenset[str], str]]]] = None,
) -> Dict[Tuple[str, str], set[str]]:
    resolver_aliases: Dict[Tuple[str, str], set[str]] = defaultdict(set)
    seen_sources: set[str] = set()
    fragments = [
        "/bedrock/pokemon/resolvers/",
        "/bedrock/pokemon/resolver/",
        "/bedrock/species/",
        "/bedrock/resolvers/",
        "/bedrock/resolver/",
    ]

    for fragment in fragments:
        for source_file, text in _iter_json_sources(search_root, fragment):
            source_key = source_file.replace("\\", "/").lower()
            if source_key in seen_sources:
                continue
            seen_sources.add(source_key)

            payload = _read_json_text(text, source_file)
            if not payload:
                continue

            species_raw = (
                payload.get("species")
                or payload.get("pokemon")
                or payload.get("speciesId")
                or payload.get("name")
            )
            species_name = _clean_species_name(_norm_text(species_raw))
            if not species_name:
                continue

            variations = payload.get("variations")
            if isinstance(variations, dict):
                variations = [variations]
            elif not isinstance(variations, list):
                alt = payload.get("variation") or payload.get("variants")
                if isinstance(alt, dict):
                    variations = [alt]
                elif isinstance(alt, list):
                    variations = alt
                else:
                    variations = []
            if not variations:
                continue

            source_stem = _resolver_file_stem(source_file)
            source_aliases = _extract_formish_aliases_from_token(species_name, source_stem)
            source_candidates: set[str] = set()
            for source_alias in source_aliases:
                source_candidates.update(
                    _resolver_form_candidates_for_value(
                        species_name,
                        source_alias,
                        dex_form_aliases,
                        species_form_aspect_aliases,
                        species_form_token_aliases,
                    )
                )

            for variation in variations:
                if not isinstance(variation, dict):
                    continue

                aspects_raw = variation.get("aspects")
                if isinstance(aspects_raw, list):
                    aspects = [_norm_text(v) for v in aspects_raw if _norm_text(v)]
                else:
                    aspect_text = _norm_text(aspects_raw)
                    aspects = [aspect_text] if aspect_text else []

                chosen_form = _resolve_form_from_aspect_set(
                    species_name,
                    aspects,
                    species_form_aspect_set_aliases,
                )

                aspect_candidates: set[str] = set()
                mapped_aspect_aliases: set[str] = set()
                for aspect in aspects:
                    form_candidates = _resolver_form_candidates_for_value(
                        species_name,
                        aspect,
                        dex_form_aliases,
                        species_form_aspect_aliases,
                        species_form_token_aliases,
                    )
                    if form_candidates:
                        aspect_candidates.update(form_candidates)
                        mapped_aspect_aliases.add(aspect)

                model_aliases: set[str] = set()
                model_candidates: set[str] = set(source_candidates)
                for ref in [
                    variation.get("model"),
                    variation.get("poser"),
                    payload.get("model"),
                    payload.get("poser"),
                ]:
                    ref_token = _normalize_resolver_token(ref)
                    if not ref_token:
                        continue
                    model_candidates.update(
                        _resolver_form_candidates_for_value(
                            species_name,
                            ref_token,
                            dex_form_aliases,
                            species_form_aspect_aliases,
                            species_form_token_aliases,
                        )
                    )
                    for form_alias in _extract_formish_aliases_from_token(species_name, ref_token):
                        model_aliases.add(form_alias)
                        model_candidates.update(
                            _resolver_form_candidates_for_value(
                                species_name,
                                form_alias,
                                dex_form_aliases,
                                species_form_aspect_aliases,
                                species_form_token_aliases,
                            )
                        )

                if not chosen_form:
                    if len(aspect_candidates) == 1:
                        chosen_form = next(iter(aspect_candidates))
                    elif len(aspect_candidates) > 1:
                        overlap = aspect_candidates & model_candidates
                        if len(overlap) == 1:
                            chosen_form = next(iter(overlap))
                        else:
                            continue
                    elif len(model_candidates) == 1:
                        chosen_form = next(iter(model_candidates))
                    elif len(model_candidates) > 1:
                        overlap = model_candidates & source_candidates
                        if len(overlap) == 1:
                            chosen_form = next(iter(overlap))
                        else:
                            continue
                    else:
                        chosen_form = "Base"

                chosen_form = _clean_form_name(chosen_form)
                key = (species_name.lower(), chosen_form.lower())

                alias_inputs: set[str] = set(model_aliases)
                if chosen_form.lower() != "base":
                    alias_inputs.update(source_aliases)
                for aspect in mapped_aspect_aliases:
                    alias_inputs.update(_extract_formish_aliases_from_token(species_name, aspect))

                for alias in _merge_form_alias_values([], alias_inputs, chosen_form):
                    resolver_aliases[key].add(alias)

    return resolver_aliases


def _parse_species_payload(
    payload: Dict[str, Any],
    source_file: str,
    translations: Dict[str, str],
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    species_form_aspect_aliases: Optional[Dict[Tuple[str, str], str]] = None,
) -> List[Dict[str, Any]]:
    # Match spawn behavior: skip unimplemented species payloads entirely.
    if _is_disabled_flag(payload.get("implemented")):
        return []

    species_file_id = _species_file_id_from_source(source_file)
    raw_species_token = _norm_text(
        payload.get("name")
        or payload.get("species")
        or payload.get("pokemon")
        or payload.get("target")
        or payload.get("speciesId")
    )
    if not raw_species_token:
        raw_species_token = species_file_id
    species_id = _species_id(raw_species_token)
    if RESOURCE_CONTEXT.get() is not None and species_file_id:
        species_id = species_file_id
    species_name = _clean_species_name(raw_species_token)
    if not species_id or not species_name:
        return []

    # A species ID containing separators still identifies a species. Names,
    # labels, and dex aliases must not turn it into a form of another species.
    base_form_name = "Base"

    species_reference_ids: set[str] = {species_id}
    if base_form_name.lower() == "base" and species_file_id:
        species_reference_ids.add(species_file_id)

    dex_number = _norm_text(payload.get("nationalPokedexNumber") or payload.get("dexNumber"))
    base_type_1, base_type_2 = _extract_types(payload)
    base_declares_types = _declares_types(payload)
    base_a1, base_a2, base_hidden = _extract_abilities(payload.get("abilities"))
    base_declares_abilities = _declares_abilities(payload)
    base_stats = _extract_stats(payload)
    base_moves = _extract_moves_grouped(payload)
    base_drops = _extract_drops(payload.get("drops"), translations)
    base_evolutions = _extract_evolutions(payload, translations, dex_form_aliases, species_form_aspect_aliases)
    base_evo_text = _evolutions_to_text(base_evolutions)
    base_description, base_desc_key = _extract_description(payload, translations)
    if not base_description:
        base_description, base_desc_key = _guess_description_translation(species_name, base_form_name, translations)

    rows: List[Dict[str, Any]] = []

    base_row = {
        "species_id": species_id,
        "species_name": species_name,
        "form_name": base_form_name,
        "_species_reference_ids": set(species_reference_ids),
        "form_aliases_json": _json_dumps([]),
        "dex_number": dex_number,
        "type_1": base_type_1,
        "type_2": base_type_2,
        "ability_1": base_a1,
        "ability_2": base_a2,
        "hidden_ability": base_hidden,
        "moves": base_moves["moves"],
        "moves_level": base_moves["moves_level"],
        "moves_tm": base_moves["moves_tm"],
        "moves_egg": base_moves["moves_egg"],
        "moves_tutor": base_moves["moves_tutor"],
        "moves_other": base_moves["moves_other"],
        "moves_level_json": base_moves["moves_level_json"],
        "moves_tm_json": base_moves["moves_tm_json"],
        "moves_egg_json": base_moves["moves_egg_json"],
        "moves_tutor_json": base_moves["moves_tutor_json"],
        "moves_other_json": base_moves["moves_other_json"],
        "drops_json": _json_dumps(base_drops),
        "evolution_methods": base_evo_text,
        "evolutions_json": _json_dumps(base_evolutions),
        "_evolution_learnable_move_targets": _evolution_learnable_move_targets(base_evolutions),
        "description": base_description,
        "description_key": base_desc_key,
        "species_source_file": source_file,
        "_declares_types": base_declares_types,
        "_declares_abilities": base_declares_abilities,
        "_raw_species_payload": payload,
        "_raw_form_payload": {},
        **base_stats,
    }
    rows.append(base_row)

    forms = payload.get("forms")
    if isinstance(forms, list):
        for form in forms:
            if not isinstance(form, dict):
                continue
            # Skip explicitly unimplemented forms.
            if _is_disabled_flag(form.get("implemented")):
                continue
            form_name = _canonical_form_name_for_species(
                species_name,
                _norm_text(form.get("name") or form.get("id")),
                dex_form_aliases,
            )
            if not form_name or form_name.lower() == "base":
                continue
            if form_name.lower() == base_form_name.lower():
                continue
            f_t1, f_t2 = _extract_types(form)
            f_declares_types = _declares_types(form)
            f_a1, f_a2, f_hidden = _extract_abilities(form.get("abilities"))
            f_declares_abilities = _declares_abilities(form)
            f_stats = _extract_stats(form)
            f_moves = _extract_moves_grouped(form)
            # Empty JSON arrays are truthy strings. Resolve inheritance from
            # the parsed lists, then build matching text, JSON, and summary.
            f_moves = _format_moves_grouped({
                bucket: (_load_json_dict_list(f_moves[bucket + "_json"])
                         or _load_json_dict_list(base_moves[bucket + "_json"]))
                for bucket in ["moves_level", "moves_tm", "moves_egg", "moves_tutor", "moves_other"]
            })
            f_drops = (
                _extract_drops(form.get("drops"), translations)
                if "drops" in form
                else base_drops
            )
            f_evolutions = _extract_evolutions(form, translations, dex_form_aliases, species_form_aspect_aliases)
            f_evo_text = _evolutions_to_text(f_evolutions)
            f_description, f_desc_key = _extract_description(form, translations)
            if not f_description:
                f_description, f_desc_key = _guess_description_translation(species_name, form_name, translations)

            if f_declares_types:
                form_type_1 = f_t1 or base_type_1
                form_type_2 = f_t2 if f_t2 else ("" if f_t1 else base_type_2)
            else:
                form_type_1 = base_type_1
                form_type_2 = base_type_2

            rows.append(
                {
                    "species_id": species_id,
                    "species_name": species_name,
                    "form_name": form_name,
                    "_species_reference_ids": set(species_reference_ids),
                    "form_aliases_json": _json_dumps(_extract_form_aliases(form, form_name)),
                    "dex_number": dex_number,
                    "type_1": form_type_1,
                    "type_2": form_type_2,
                    "ability_1": f_a1 if f_declares_abilities else base_a1,
                    "ability_2": f_a2 if f_declares_abilities else base_a2,
                    "hidden_ability": f_hidden if f_declares_abilities else base_hidden,
                    **f_moves,
                    "drops_json": _json_dumps(f_drops),
                    "evolution_methods": f_evo_text or base_evo_text,
                    "evolutions_json": _json_dumps(f_evolutions if f_evolutions else base_evolutions),
                    "_evolution_learnable_move_targets": _evolution_learnable_move_targets(
                        f_evolutions if f_evolutions else base_evolutions
                    ),
                    "description": f_description or base_description,
                    "description_key": f_desc_key or base_desc_key,
                    "species_source_file": source_file,
                    "_declares_types": f_declares_types,
                    "_declares_abilities": f_declares_abilities,
                    "_raw_species_payload": payload,
                    "_raw_form_payload": form,
                    "stat_hp": f_stats["stat_hp"] or base_stats["stat_hp"],
                    "stat_attack": f_stats["stat_attack"] or base_stats["stat_attack"],
                    "stat_defense": f_stats["stat_defense"] or base_stats["stat_defense"],
                    "stat_special_attack": f_stats["stat_special_attack"] or base_stats["stat_special_attack"],
                    "stat_special_defense": f_stats["stat_special_defense"] or base_stats["stat_special_defense"],
                    "stat_speed": f_stats["stat_speed"] or base_stats["stat_speed"],
                }
            )
    return rows


def _extract_spawn_species_and_form(
    spawn_entry: Dict[str, Any],
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    species_form_aspect_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    species_form_token_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    known_species_lookup: Optional[Dict[str, str]] = None,
) -> Optional[Tuple[str, str]]:
    def _normalize_spawn_tokens(raw: str) -> List[str]:
        cleaned = _norm_text(raw).lower()
        if not cleaned:
            return []
        raw_tokens = [token for token in re.split(r"\s+", cleaned) if token]
        if not raw_tokens:
            return []

        # Only the leading species identifier may be namespaced. Colons and
        # slashes in later property values belong to resource locations such as
        # held_item=minecraft:cod and must remain untouched.
        species_token = raw_tokens[0]
        if ":" in species_token:
            species_token = species_token.split(":", 1)[1]
        if "/" in species_token:
            species_token = species_token.rsplit("/", 1)[-1]

        tokens: List[str] = []
        for token in [species_token, *raw_tokens[1:]]:
            if not token:
                continue
            # Cobblemon properties use key=value syntax. Keep those tokens intact
            # so keys such as min_perfect_ivs are not mistaken for form names.
            if "=" in token:
                tokens.append(token)
            else:
                tokens.extend(part for part in token.split("_") if part)
        return tokens

    def _resolve_form_from_candidates(
        species_name: str,
        candidates: List[str],
        allow_canonical_fallback: bool = True,
    ) -> str:
        species_key = species_name.lower()
        for candidate in candidates:
            candidate_norm = _norm_text(candidate).lower()
            if not candidate_norm:
                continue
            if species_form_aspect_aliases:
                mapped = species_form_aspect_aliases.get((species_key, candidate_norm))
                if mapped:
                    return mapped
            if species_form_token_aliases:
                mapped = species_form_token_aliases.get((species_key, candidate_norm))
                if mapped:
                    return mapped
            if allow_canonical_fallback and "=" not in candidate_norm:
                cleaned = _clean_form_name(candidate_norm)
                if dex_form_aliases:
                    mapped = dex_form_aliases.get((species_key, cleaned.lower()))
                    if mapped and mapped.lower() != "base":
                        return mapped
        return "Base"

    def _candidate_forms_from_tokens(tokens: List[str]) -> Tuple[List[str], List[str]]:
        keyed_candidates: List[str] = []
        plain_candidates: List[str] = []
        for token in tokens:
            token_norm = _norm_text(token).lower()
            if not token_norm:
                continue
            if "=" in token_norm:
                lhs, rhs = token_norm.split("=", 1)
                lhs = lhs.strip()
                rhs = rhs.strip()
                if lhs and rhs:
                    keyed_candidates.extend(
                        [
                            f"{lhs}={rhs}",
                            rhs,
                            f"{rhs}-{lhs}",
                            f"{rhs}_{lhs}",
                            f"{lhs}-{rhs}",
                            f"{lhs}_{rhs}",
                        ]
                    )
                    if "breed" in lhs:
                        keyed_candidates.extend([f"{rhs}-breed", f"{rhs}_breed"])
                else:
                    keyed_candidates.append(token_norm)
            else:
                plain_candidates.append(token_norm)
        return keyed_candidates, plain_candidates

    def _resolve_known_species_from_tokens(tokens: List[str], known_map: Dict[str, str]) -> Tuple[str, List[str]]:
        if not tokens or not known_map:
            return ("", tokens)
        max_take = min(len(tokens), 4)
        for take in range(max_take, 0, -1):
            prefix_tokens = tokens[:take]
            spaced = " ".join(prefix_tokens).strip()
            compact = "".join(prefix_tokens).strip()
            if spaced in known_map:
                return (known_map[spaced], tokens[take:])
            if compact in known_map:
                return (known_map[compact], tokens[take:])
        return ("", tokens)

    pokemon_raw = _norm_text(spawn_entry.get("pokemon"))
    if not pokemon_raw:
        return None

    explicit_form = _norm_text(spawn_entry.get("form") or spawn_entry.get("variant"))
    known_species = (known_species_lookup if isinstance(known_species_lookup, _KnownSpeciesLookup)
                     else {k: v for k, v in (known_species_lookup or {}).items() if k and v})
    pokemon_species_token = _species_token(pokemon_raw)
    pokemon_species_compact = _species_token_compact(pokemon_raw)
    species_name = ""
    if pokemon_species_token and pokemon_species_token in known_species:
        species_name = known_species[pokemon_species_token]
    elif pokemon_species_compact and pokemon_species_compact in known_species:
        species_name = known_species[pokemon_species_compact]

    if species_name:
        if explicit_form:
            form_name = _canonical_form_name_for_species(species_name, explicit_form, dex_form_aliases)
        else:
            form_name = "Base"
        return (species_name, form_name if form_name else "Base")

    pokemon_tokens = _normalize_spawn_tokens(pokemon_raw)
    if not pokemon_tokens:
        return None
    resolved_known_species, remaining_tokens = _resolve_known_species_from_tokens(pokemon_tokens, known_species)
    if resolved_known_species:
        species_name = resolved_known_species
        keyed_from_pokemon, plain_from_pokemon = _candidate_forms_from_tokens(remaining_tokens)
    else:
        species_name = _clean_species_name(pokemon_tokens[0])
        keyed_from_pokemon, plain_from_pokemon = _candidate_forms_from_tokens(pokemon_tokens[1:])
    inferred_form = _canonical_form_name_for_species(species_name, " ".join(plain_from_pokemon), dex_form_aliases)

    form_name = "Base"
    if explicit_form:
        keyed_from_explicit, plain_from_explicit = _candidate_forms_from_tokens([explicit_form])
        # Allow canonical fallback on non '=' keyed candidates (e.g. "combat")
        # so combinations like "paldean bull_breed=combat" can resolve to
        # concrete forms such as "Paldea Combat".
        resolved = _resolve_form_from_candidates(species_name, keyed_from_explicit, allow_canonical_fallback=True)
        if resolved.lower() == "base":
            resolved = _resolve_form_from_candidates(species_name, plain_from_explicit, allow_canonical_fallback=True)
        if resolved.lower() != "base":
            form_name = resolved
        else:
            form_name = _canonical_form_name_for_species(species_name, explicit_form, dex_form_aliases)
    elif inferred_form and inferred_form.lower() != "base":
        combo_candidates: List[str] = []
        for cand in keyed_from_pokemon + plain_from_pokemon:
            cand_norm = _norm_text(cand).lower()
            if not cand_norm or "=" in cand_norm:
                continue
            combo_candidates.append(f"{inferred_form} {cand_norm}")
        combo_resolved = _resolve_form_from_candidates(species_name, combo_candidates, allow_canonical_fallback=False)
        if combo_resolved.lower() != "base":
            form_name = combo_resolved
        else:
            keyed_resolved = _resolve_form_from_candidates(species_name, keyed_from_pokemon, allow_canonical_fallback=True)
            if keyed_resolved.lower() != "base":
                form_name = keyed_resolved
            else:
                resolved = _resolve_form_from_candidates(
                    species_name,
                    [inferred_form] + plain_from_pokemon + keyed_from_pokemon,
                )
                form_name = resolved if resolved.lower() != "base" else inferred_form
    else:
        cond = spawn_entry.get("condition") if isinstance(spawn_entry.get("condition"), dict) else {}
        candidate_aspects: List[str] = []
        for key in ["aspects", "neededAspects", "aspectsNeeded", "requiredAspects"]:
            val = cond.get(key)
            if isinstance(val, list):
                candidate_aspects.extend(_norm_text(x).lower() for x in val if _norm_text(x))
            elif isinstance(val, str):
                candidate_aspects.append(val.lower())
        val = spawn_entry.get("aspects")
        if isinstance(val, list):
            candidate_aspects.extend(_norm_text(x).lower() for x in val if _norm_text(x))
        elif isinstance(val, str):
            candidate_aspects.append(val.lower())
        form_name = _resolve_form_from_candidates(species_name, keyed_from_pokemon + candidate_aspects + plain_from_pokemon)

    return (species_name, form_name)


def _collect_species_rows(
    search_root: Path,
    translations: Dict[str, str],
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    species_form_aspect_aliases: Optional[Dict[Tuple[str, str], str]] = None,
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    merged: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for fragment in ["/species/", "/species_additions/"]:
        for source_file, text in _iter_json_sources(search_root, fragment):
            payload = _read_json_text(text, source_file)
            if not payload:
                continue
            for row in _parse_species_payload(
                payload,
                source_file,
                translations,
                dex_form_aliases,
                species_form_aspect_aliases,
            ):
                key = _entry_key(row["species_id"], row["form_name"])
                if key not in merged:
                    merged[key] = dict(row)
                    merged[key]["_species_sources"] = {row["species_source_file"]}
                    merged[key]["_species_reference_ids"] = set(row.get("_species_reference_ids", []))
                    merged[key]["_raw_species_payloads"] = [_json_dumps(row.get("_raw_species_payload", {}))]
                    merged[key]["_raw_form_payloads"] = [_json_dumps(row.get("_raw_form_payload", {}))]
                    merged[key]["_evolution_learnable_move_targets"] = list(
                        row.get("_evolution_learnable_move_targets", [])
                    )
                else:
                    existing = merged[key]
                    if row.get("_declares_types"):
                        existing["_declares_types"] = True
                    if row.get("_declares_abilities"):
                        existing["_declares_abilities"] = True
                    for field in [
                        "dex_number",
                        "type_1",
                        "type_2",
                        "ability_1",
                        "ability_2",
                        "hidden_ability",
                        "moves",
                        "moves_level",
                        "moves_tm",
                        "moves_egg",
                        "moves_tutor",
                        "moves_other",
                        "moves_level_json",
                        "moves_tm_json",
                        "moves_egg_json",
                        "moves_tutor_json",
                        "moves_other_json",
                        "drops_json",
                        "description",
                        "description_key",
                        "stat_hp",
                        "stat_attack",
                        "stat_defense",
                        "stat_special_attack",
                        "stat_special_defense",
                        "stat_speed",
                    ]:
                        if _is_effectively_empty(existing.get(field)) and not _is_effectively_empty(row.get(field)):
                            existing[field] = row[field]
                    existing["evolution_methods"] = _merge_semicolon_text(
                        existing.get("evolution_methods", ""),
                        row.get("evolution_methods", ""),
                    )
                    existing["evolutions_json"] = _merge_evolutions_json(
                        existing.get("evolutions_json", "[]"),
                        row.get("evolutions_json", "[]"),
                    )
                    existing.setdefault("_evolution_learnable_move_targets", []).extend(
                        row.get("_evolution_learnable_move_targets", [])
                    )
                    existing.setdefault("_species_reference_ids", set()).update(row.get("_species_reference_ids", []))
                    existing["_species_sources"].add(row["species_source_file"])

                    sp_json = _json_dumps(row.get("_raw_species_payload", {}))
                    if sp_json not in existing["_raw_species_payloads"]:
                        existing["_raw_species_payloads"].append(sp_json)

                    fp_json = _json_dumps(row.get("_raw_form_payload", {}))
                    if fp_json not in existing["_raw_form_payloads"]:
                        existing["_raw_form_payloads"].append(fp_json)

    for (species_key, form_key), row in merged.items():
        if form_key == "base" or row.get("_declares_types"):
            continue
        if _norm_text(row.get("type_1")) or _norm_text(row.get("type_2")):
            continue
        base_row = merged.get((species_key, "base"))
        if not base_row:
            continue
        base_type_1 = _norm_text(base_row.get("type_1"))
        base_type_2 = _norm_text(base_row.get("type_2"))
        if base_type_1 or base_type_2:
            row["type_1"] = base_type_1
            row["type_2"] = base_type_2
    collapse_identity_forms(merged)
    return merged


def _spawn_query_has_property(pokemon_query: Any, property_name: str, expected_value: str) -> bool:
    query = _norm_text(pokemon_query).lower()
    if not query:
        return False
    return bool(
        re.search(
            rf"(?:^|\s){re.escape(property_name.lower())}\s*=\s*{re.escape(expected_value.lower())}(?:\s|$)",
            query,
        )
    )


def _summarize_herd_member(
    member: Dict[str, Any],
    parsed: Optional[Tuple[str, str]],
    known_species_names: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    pokemon_query = _norm_text(member.get("pokemon"))
    species_id = parsed[0] if parsed else ""
    form_name = parsed[1] if parsed else "Base"
    species_name = (known_species_names or {}).get(species_id, "")
    if not species_name and species_id:
        species_name = _clean_species_name(species_id)
    if not species_name and pokemon_query:
        species_name = _clean_species_name(pokemon_query.split(None, 1)[0])
    return {
        "pokemon": pokemon_query,
        "species_id": species_id,
        "species_name": species_name,
        "form_name": form_name,
        "level": _norm_text(member.get("level") or member.get("levelRange")),
        "level_offset": _norm_text(member.get("levelRangeOffset")),
        "weight": _norm_text(member.get("weight")),
        "max_times": _norm_text(member.get("maxTimes")),
        "is_leader": member.get("isLeader") is True,
        "is_follower": member.get("isFollower") is True,
        "is_alpha": _spawn_query_has_property(pokemon_query, "alpha", "true"),
    }


def _summarize_spawn_entry(
    spawn: Dict[str, Any],
    source_file: str,
    spawn_kind: str = "standard",
    herd_members: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    presets = spawn.get("presets")
    if isinstance(presets, list):
        presets_text = "; ".join(_norm_text(x) for x in presets if _norm_text(x))
    elif isinstance(presets, dict):
        presets_text = _json_dumps(presets)
    else:
        presets_text = _norm_text(presets)
    weight_multipliers = (
        spawn.get("weightMultiplier")
        if "weightMultiplier" in spawn
        else spawn.get("weightMultipliers", {})
    )
    return {
        "spawn_id": _norm_text(spawn.get("id")),
        "pokemon": _norm_text(spawn.get("pokemon")),
        "form": _norm_text(spawn.get("form") or spawn.get("variant")),
        "type": _norm_text(spawn.get("type")),
        "spawn_kind": spawn_kind,
        "context": _norm_text(spawn.get("context") or spawn.get("spawnablePositionType")),
        "bucket": _norm_text(spawn.get("bucket")),
        "level": _norm_text(spawn.get("level") or spawn.get("levelRange")),
        "weight": _norm_text(spawn.get("weight")),
        "weight_multiplier_json": _json_dumps(weight_multipliers),
        "presets": presets_text,
        "condition_json": _json_dumps(spawn.get("condition", {})),
        "anticondition_json": _json_dumps(spawn.get("anticondition", {})),
        "max_herd_size": _norm_text(spawn.get("maxHerdSize")),
        "herd_members": herd_members or [],
        "source_file": source_file,
    }


def _habitat_resource_id_from_source(source_file: str) -> str:
    normalized = source_file.replace("\\", "/")
    archive_entry = normalized.split("!/", 1)[-1]
    match = re.search(r"(?:^|/)data/([^/]+)/habitat_pools/(.+)\.json$", archive_entry, flags=re.IGNORECASE)
    if match:
        return f"{match.group(1).lower()}:{match.group(2).lower()}"

    match = re.search(r"(?:^|/)habitat_pools/(.+)\.json$", archive_entry, flags=re.IGNORECASE)
    if match:
        return f"world:{match.group(1).lower()}"
    return ""


def _habitat_display_name(
    raw_name: Any,
    habitat_id: str,
    translations: Optional[Dict[str, str]] = None,
) -> str:
    name = _norm_text(raw_name)
    translated = _translate_key(name, translations or {})
    if translated:
        return translated
    if name and not re.fullmatch(r"[a-z0-9_.-]+", name, flags=re.IGNORECASE):
        return name
    habitat_path = habitat_id.split(":", 1)[-1] if habitat_id else name
    habitat_path = habitat_path.rsplit("/", 1)[-1]
    return _title_words(habitat_path.replace("_", " ").replace("-", " "))


def _iter_blood_moon_spawns(search_root: Path) -> Iterable[Tuple[str, Dict[str, Any]]]:
    # Fai loads this single server config, not similarly named backup files or
    # spawn-pool JSON inside the mod archive. Its root is an array of entries.
    path = search_root / "config" / "faismythicalmonstrosities_blood_moon_spawns.json"
    if not path.is_file():
        return
    try:
        entries = json.loads(_read_filesystem_source(path).lstrip("\ufeff"))
        if not isinstance(entries, list):
            raise ValueError("expected an array of blood moon spawn entries")
    except (OSError, ValueError) as exc:
        print(f"[WARN] Failed to read blood moon spawns from {path}: {exc}")
        return

    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict) or not _norm_text(entry.get("species")):
            continue
        try:
            weight = float(entry.get("weight", 0))
            minimum_level = max(1, int(entry.get("minLevel", 1)))
            maximum_level = max(minimum_level, int(entry.get("maxLevel", 1)))
            intensity = min(1.0, max(0.0, float(entry.get("minIntensity", 0))))
        except (TypeError, ValueError, OverflowError):
            print(f"[WARN] Invalid blood moon spawn entry {index} in {path}")
            continue
        if not math.isfinite(weight) or weight <= 0:
            continue
        conditions: Dict[str, Any] = {"bloodMoonOnly": True, "minBloodMoonIntensity": intensity}
        for source_key, condition_key in (
            ("requiredBiomeTags", "biomes"), ("minY", "minY"), ("maxY", "maxY"),
            ("requiredMoonPhase", "moonPhase"), ("requiredLunarEvent", "lunarEvent"),
            ("minBlockLight", "minLight"), ("maxBlockLight", "maxLight"),
            ("minSkyLight", "minSkyLight"), ("maxSkyLight", "maxSkyLight"),
            ("requiredNearbyFluid", "requiredNearbyFluid"), ("nearbyFluidRadius", "nearbyFluidRadius"),
        ):
            value = entry.get(source_key)
            if value not in (None, "", [], {}):
                conditions[condition_key] = value
        # False means no sky restriction in Fai's table, not "must be sheltered".
        if entry.get("requiresOpenSky") is True:
            conditions["canSeeSky"] = True
        weather = _norm_text(entry.get("requiredWeather")).lower()
        if weather == "clear":
            conditions["isRaining"] = False
            conditions["isThundering"] = False
        elif weather == "rain":
            conditions["isRaining"] = True
            conditions["isThundering"] = False
        elif weather == "thunder":
            conditions["isThundering"] = True
        anticonditions: Dict[str, Any] = {}
        for source_key, condition_key in (("excludedBiomeTags", "biomes"), ("excludedMoonPhases", "moonPhase")):
            if entry.get(source_key):
                anticonditions[condition_key] = entry[source_key]
        query = _norm_text(entry["species"])
        for key in ("ability", "scale"):
            if entry.get(key) not in (None, ""):
                query += f" {key}={_norm_text(entry[key])}"
        yield str(path), {
            "id": f"blood-moon-{index}", "type": "pokemon-blood-moon",
            "pokemon": query, "weight": weight,
            "level": f"{minimum_level}-{maximum_level}",
            "condition": conditions, "anticondition": anticonditions,
            "is_miniboss": _norm_text(entry.get("condition")).lower() == "miniboss",
            "miniboss_title": _norm_text(entry.get("minibossTitle")),
            "blood_moon_config": entry,
        }


def _collect_spawn_index(
    search_root: Path,
    dex_form_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    species_form_aspect_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    species_form_token_aliases: Optional[Dict[Tuple[str, str], str]] = None,
    known_species_lookup: Optional[Dict[str, str]] = None,
    known_species_names: Optional[Dict[str, str]] = None,
    translations: Optional[Dict[str, str]] = None,
    form_resolver: Optional[SpeciesFormResolver] = None,
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    def _is_disabled(value: Any) -> bool:
        if isinstance(value, bool):
            return not value
        if isinstance(value, (int, float)):
            return value == 0
        if isinstance(value, str):
            return value.strip().lower() in {"false", "0", "no", "off", "disabled"}
        return False

    spawn_index: Dict[Tuple[str, str], Dict[str, Any]] = defaultdict(
        lambda: {
            "biomes": set(),
            "rarity_weights": [],
            "contexts": set(),
            "buckets": set(),
            "spawn_sources": set(),
            "spawn_entries": [],
        }
    )

    def _add_spawn_to_index(
        key: Tuple[str, str],
        spawn: Dict[str, Any],
        source_file: str,
        summary: Dict[str, Any],
        include_rarity_weight: bool = True,
    ) -> None:
        if form_resolver is not None:
            if summary.get("herd_members"):
                _add_resolved_spawn_to_index(key, spawn, source_file, summary, include_rarity_weight)
                return
            for form in form_resolver.resolve_spawn(key[0], spawn, key[1]):
                _add_resolved_spawn_to_index(_entry_key(key[0], form), spawn, source_file, summary, include_rarity_weight)
            return
        _add_resolved_spawn_to_index(key, spawn, source_file, summary, include_rarity_weight)

    def _add_resolved_spawn_to_index(
        key: Tuple[str, str], spawn: Dict[str, Any], source_file: str,
        summary: Dict[str, Any], include_rarity_weight: bool,
    ) -> None:
        slot = spawn_index[key]
        cond = spawn.get("condition") if isinstance(spawn.get("condition"), dict) else {}

        for biome_key in ["biomes", "biome", "neededBaseBlocks", "neededNearbyBlocks", "structures"]:
            value = cond.get(biome_key)
            if isinstance(value, list):
                slot["biomes"].update(_norm_text(v) for v in value if _norm_text(v))
            elif isinstance(value, str):
                slot["biomes"].add(_norm_text(value))

        weight = spawn.get("weight")
        if include_rarity_weight and isinstance(weight, (int, float)):
            slot["rarity_weights"].append(float(weight))

        context_val = _norm_text(spawn.get("context") or spawn.get("spawnablePositionType"))
        if context_val:
            slot["contexts"].add(context_val)

        bucket_val = _norm_text(spawn.get("bucket"))
        if bucket_val:
            slot["buckets"].add(bucket_val)

        slot["spawn_sources"].add(source_file)
        slot["spawn_entries"].append(summary)

    for source_file, text in _iter_json_sources(search_root, "/spawn_pool_world/"):
        payload = _read_json_text(text, source_file)
        if not payload:
            continue
        # Some spawn pool files gate all internal spawns behind a root-level enabled flag.
        if _is_disabled(payload.get("enabled")):
            continue
        spawns = payload.get("spawns")
        if not isinstance(spawns, list):
            continue

        for sp in spawns:
            if not isinstance(sp, dict):
                continue
            # Skip disabled spawn entries.
            if _is_disabled(sp.get("enabled")):
                continue

            herdable_pokemon = sp.get("herdablePokemon")
            if isinstance(herdable_pokemon, list):
                parsed_members: List[Tuple[Optional[Tuple[str, str]], Dict[str, Any]]] = []
                possible_member_forms: List[List[str]] = []
                has_alpha_member = False
                for member in herdable_pokemon:
                    if not isinstance(member, dict) or _is_disabled(member.get("enabled")):
                        continue
                    parsed_member = _extract_spawn_species_and_form(
                        member,
                        dex_form_aliases,
                        species_form_aspect_aliases,
                        species_form_token_aliases,
                        known_species_lookup,
                    )
                    if form_resolver is not None and parsed_member:
                        resolved_forms = form_resolver.resolve_spawn(parsed_member[0], member, parsed_member[1])
                    else:
                        resolved_forms = [parsed_member[1]] if parsed_member else []
                    resolved_member = (parsed_member[0], resolved_forms[0]) if parsed_member and resolved_forms else parsed_member
                    member_summary = _summarize_herd_member(member, resolved_member, known_species_names)
                    has_alpha_member = has_alpha_member or bool(member_summary.get("is_alpha"))
                    parsed_members.append((resolved_member, member_summary))
                    possible_member_forms.append(resolved_forms)

                # A single herd event can list the same species/form more than
                # once, most notably as both an alpha leader and a follower.
                # Index that event only once per participating entry while
                # marking every matching pool slot as the page's focus member.
                member_indexes_by_key: Dict[Tuple[str, str], set[int]] = defaultdict(set)
                for member_index, (parsed_member, _member_summary) in enumerate(parsed_members):
                    if parsed_member:
                        for possible_form in possible_member_forms[member_index]:
                            member_indexes_by_key[_entry_key(parsed_member[0], possible_form)].add(member_index)

                spawn_kind = "alpha" if has_alpha_member else "herd"
                for key, focus_indexes in member_indexes_by_key.items():
                    summarized_members = [
                        {**member_summary, "is_focus": member_index in focus_indexes,
                         "form_name": key[1].title() if member_index in focus_indexes else member_summary["form_name"]}
                        for member_index, (_parsed_member, member_summary) in enumerate(parsed_members)
                    ]
                    summary = _summarize_spawn_entry(
                        sp,
                        source_file,
                        spawn_kind=spawn_kind,
                        herd_members=summarized_members,
                    )
                    _add_spawn_to_index(key, sp, source_file, summary)
                continue

            parsed = _extract_spawn_species_and_form(
                sp,
                dex_form_aliases,
                species_form_aspect_aliases,
                species_form_token_aliases,
                known_species_lookup,
            )
            if not parsed:
                continue
            key = _entry_key(parsed[0], parsed[1])
            _add_spawn_to_index(
                key,
                sp,
                source_file,
                _summarize_spawn_entry(sp, source_file),
            )

    for source_file, text in _iter_json_sources(search_root, "/habitat_pools/"):
        payload = _read_json_text(text, source_file)
        if not payload or _is_disabled(payload.get("enabled")):
            continue
        spawns = payload.get("spawns")
        if not isinstance(spawns, list):
            continue

        habitat_id = _habitat_resource_id_from_source(source_file)
        habitat_name_key = _norm_text(payload.get("name"))
        habitat_name = _habitat_display_name(habitat_name_key, habitat_id, translations)
        habitat_type = _norm_text(payload.get("type"))

        for habitat_index, raw_spawn in enumerate(spawns, start=1):
            if not isinstance(raw_spawn, dict) or _is_disabled(raw_spawn.get("enabled")):
                continue
            species = _norm_text(raw_spawn.get("species"))
            if not species:
                continue
            modifiers = _norm_text(raw_spawn.get("modifiers"))
            pokemon_query = " ".join(value for value in [species, modifiers] if value)

            # Habitat spawns are converted by Cobblemon into ordinary spawn
            # details at runtime. Mirror that conversion enough to reuse the
            # existing species/form resolver and condition presentation.
            spawn = dict(raw_spawn)
            spawn["pokemon"] = pokemon_query
            spawn["id"] = f"habitat-{habitat_id.replace(':', '-').replace('/', '-')}-{habitat_index}"
            spawn["type"] = "pokemon-habitat"
            condition = dict(spawn.get("condition")) if isinstance(spawn.get("condition"), dict) else {}
            for source_key, condition_key in (
                ("timeRange", "timeRange"),
                ("minLight", "minLight"),
                ("maxLight", "maxLight"),
                ("phases", "habitatPhases"),
            ):
                value = raw_spawn.get(source_key)
                if value not in (None, ""):
                    condition[condition_key] = value
            spawn["condition"] = condition

            parsed = _extract_spawn_species_and_form(
                spawn,
                dex_form_aliases,
                species_form_aspect_aliases,
                species_form_token_aliases,
                known_species_lookup,
            )
            if not parsed:
                continue
            key = _entry_key(parsed[0], parsed[1])
            summary = _summarize_spawn_entry(spawn, source_file, spawn_kind="habitat")
            summary.update(
                {
                    "habitat_id": habitat_id,
                    "habitat_name": habitat_name,
                    "habitat_name_key": habitat_name_key,
                    "habitat_type": habitat_type,
                    "habitat_phases": _norm_text(raw_spawn.get("phases")),
                    "habitat_modifiers": modifiers,
                }
            )
            # Habitat selection weights are local to their habitat/spawner
            # context and must not alter the aggregate world-spawn rarity.
            _add_spawn_to_index(
                key,
                spawn,
                source_file,
                summary,
                include_rarity_weight=False,
            )

    for source_file, spawn in _iter_blood_moon_spawns(search_root):
        parsed = _extract_spawn_species_and_form(
            spawn, dex_form_aliases, species_form_aspect_aliases,
            species_form_token_aliases, known_species_lookup,
        )
        if not parsed:
            continue
        summary = _summarize_spawn_entry(spawn, source_file, spawn_kind="blood-moon")
        summary.update({key: spawn[key] for key in ("is_miniboss", "miniboss_title", "blood_moon_config")})
        # These weights select among event entries, not ordinary world spawns.
        _add_spawn_to_index(_entry_key(*parsed), spawn, source_file, summary, include_rarity_weight=False)

    return spawn_index


def _weight_to_rarity(weights: List[float]) -> str:
    if not weights:
        return ""
    avg = sum(weights) / len(weights)
    if avg >= 30:
        return "Common"
    if avg >= 10:
        return "Uncommon"
    if avg >= 3:
        return "Rare"
    return "Ultra Rare"


class _KnownSpeciesLookup(dict):
    """Species lookup already validated once for the entire generation pass."""


def _build_known_species_lookup(species_rows: Dict[Tuple[str, str], Dict[str, Any]]) -> Dict[str, str]:
    canonical_ids: set[str] = set()
    alias_buckets: Dict[str, set[str]] = defaultdict(set)
    for row in species_rows.values():
        species_id = _norm_text(row.get("species_id"))
        if not species_id:
            continue
        canonical_ids.add(species_id)
        for reference_id in row.get("_species_reference_ids", []) or []:
            reference_id = _species_id(reference_id)
            if reference_id and reference_id != species_id:
                alias_buckets[reference_id].add(species_id)

    lookup: Dict[str, str] = {species_id: species_id for species_id in canonical_ids}
    for reference_id, targets in alias_buckets.items():
        if len(targets) != 1:
            continue
        target = next(iter(targets))
        if reference_id in canonical_ids and reference_id != target:
            continue
        lookup.setdefault(reference_id, target)
    return _KnownSpeciesLookup(lookup)


def _resolve_known_species_id(raw_species: Any, known_species_lookup: Optional[Dict[str, str]]) -> str:
    if not known_species_lookup:
        return ""
    token = _species_id(raw_species)
    return known_species_lookup.get(token, "")


def _resolve_species_relationship_ids(
    species_rows: Dict[Tuple[str, str], Dict[str, Any]],
    known_species_lookup: Dict[str, str],
) -> None:
    for row in species_rows.values():
        evolutions = _load_json_dict_list(row.get("evolutions_json", "[]"))
        if not evolutions:
            row["_evolution_learnable_move_targets"] = []
            continue

        changed = False
        for evo in evolutions:
            target_species_id = _norm_text(evo.get("target_species_id")) or _species_id(evo.get("target_species_name"))
            if not target_species_id:
                continue
            resolved_species_id = _resolve_known_species_id(target_species_id, known_species_lookup) or target_species_id
            if evo.get("target_species_id") != resolved_species_id:
                evo["target_species_id"] = resolved_species_id
                changed = True

            target_form = _norm_text(evo.get("target_form_name") or "Base") or "Base"
            target_row = species_rows.get(_entry_key(resolved_species_id, target_form))
            if not target_row and target_form.lower() != "base":
                target_row = species_rows.get(_entry_key(resolved_species_id, "Base"))
            if target_row:
                target_species_name = _norm_text(target_row.get("species_name"))
                if target_species_name and evo.get("target_species_name") != target_species_name:
                    evo["target_species_name"] = target_species_name
                    changed = True

        if changed:
            row["evolutions_json"] = _json_dumps(evolutions)
            row["evolution_methods"] = _evolutions_to_text(evolutions)
        row["_evolution_learnable_move_targets"] = _evolution_learnable_move_targets(evolutions)


def _collect_form_features(search_root: Path) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[str]]]:
    providers: Dict[str, Dict[str, Any]] = {}
    assignments: Dict[str, List[str]] = defaultdict(list)
    for source, text in _iter_json_sources(search_root, "/species_features/"):
        payload = _read_json_text(text, source)
        if payload:
            providers.setdefault(Path(source.replace("\\", "/")).stem, payload)
    for source, text in _iter_json_sources(search_root, "/species_feature_assignments/"):
        payload = _read_json_text(text, source)
        if not payload:
            continue
        for species in payload.get("pokemon", []):
            key = re.sub(r"[^a-z0-9]", "", _species_id(species))
            for feature in payload.get("features", []):
                if feature not in assignments[key]:
                    assignments[key].append(feature)
    return providers, dict(assignments)


def _iter_unique_item_resources(search_root: Path, folder: str):
    seen = set()
    for source, text in _iter_json_sources(search_root, f"/{folder}/"):
        normalized = source.replace("\\", "/")
        match = re.search(rf"/data/([^/]+)/{folder}/(.+)$", "/" + normalized)
        resource_id = match.groups() if match else (source,)
        if resource_id in seen:
            continue
        seen.add(resource_id)
        payload = _read_json_text(text, source)
        if payload:
            yield source, payload


def build_rows(
    search_root: Path,
    translations: Optional[Dict[str, str]] = None,
    include_bedrock_resolvers: bool = True,
) -> List[Dict[str, Any]]:
    if translations is None:
        translations = _collect_translations(search_root)
    elif not isinstance(translations, TranslationIndex):
        translations = TranslationIndex(translations)
    dex_form_aliases = _collect_dex_form_aliases(search_root)
    species_form_aspect_aliases = _collect_species_form_aspect_aliases(search_root, dex_form_aliases)
    species_form_token_aliases = _collect_species_form_token_aliases(search_root, dex_form_aliases)
    species_form_aspect_set_aliases = _collect_species_form_aspect_set_aliases(search_root, dex_form_aliases)
    resolver_form_aliases: Dict[Tuple[str, str], set[str]] = {}
    if include_bedrock_resolvers:
        resolver_form_aliases = _collect_bedrock_resolver_form_aliases(
            search_root,
            dex_form_aliases,
            species_form_aspect_aliases,
            species_form_token_aliases,
            species_form_aspect_set_aliases,
        )
    species_rows = _collect_species_rows(
        search_root,
        translations,
        dex_form_aliases,
        species_form_aspect_aliases,
    )
    providers, assignments = _collect_form_features(search_root)
    resources = lambda folder: _iter_unique_item_resources(search_root, folder)
    interactions = list(resources("pokemon_interactions"))
    initial_resolver = SpeciesFormResolver(species_rows, providers, assignments)
    visual_aspects = defaultdict(list)
    visual_textures = defaultdict(list)
    visual_layer_textures = defaultdict(lambda: defaultdict(list))
    for fragment in ("/bedrock/pokemon/resolvers/", "/bedrock/pokemon/resolver/", "/bedrock/species/", "/bedrock/resolvers/", "/bedrock/resolver/"):
        for source, text in _iter_json_sources(search_root, fragment):
            payload = _read_json_text(text, source)
            if not payload:
                continue
            species = _species_id(payload.get("species") or payload.get("pokemon") or payload.get("speciesId"))
            base_model = next((v.get("model") for v in payload.get("variations", [])
                               if isinstance(v, dict) and not v.get("aspects") and v.get("model")), "")
            for variation in payload.get("variations", []):
                if isinstance(variation, dict) and (variation.get("texture") or variation.get("model") or variation.get("layers")):
                    visual_aspects[species].append(frozenset(variation.get("aspects", [])))
                    if variation.get("texture") and (not variation.get("model") or variation.get("model") == base_model):
                        visual_textures[species].append((frozenset(variation.get("aspects", [])), source, variation["texture"], ""))
                    for layer in variation.get("layers", []):
                        if isinstance(layer, dict) and isinstance(layer.get("texture"), str) and layer.get("name"):
                            visual_textures[species].append((frozenset(variation.get("aspects", [])), source, layer["texture"], layer["name"]))
                            visual_layer_textures[species][layer["name"]].append((source, layer["texture"]))
    add_interaction_appearance_rows(species_rows, initial_resolver, interactions, visual_aspects,
                                    _build_known_species_lookup(species_rows))
    form_resolver = SpeciesFormResolver(species_rows, providers, assignments)
    form_resolver.prepare_rows(species_rows)
    known_species_lookup = _build_known_species_lookup(species_rows)
    item_catalog = ItemComponentCatalog((entry for folder in ("recipe", "recipes")
                                        for entry in resources(folder)), translations)
    def item_meta(value):
        raw, components = item_predicate(value)
        if not raw:
            return None
        is_tag = raw.startswith("#")
        item_id = _normalize_item_id(raw.lstrip("#"))
        if not item_id:
            return None
        if is_tag:
            tag_names = {
                "c:tools/brush": ("Any brush", "minecraft:brush"),
                "c:tools/brushes": ("Any brush", "minecraft:brush"),
                "minecraft:pickaxes": ("Any pickaxe", "minecraft:iron_pickaxe"),
                "minecraft:shovels": ("Any shovel", "minecraft:iron_shovel"),
                "minecraft:axes": ("Any axe", "minecraft:iron_axe"),
                "minecraft:hoes": ("Any hoe", "minecraft:iron_hoe"),
                "c:tools/shear": ("Any shears", "minecraft:shears"),
                "c:tools/shears": ("Any shears", "minecraft:shears"),
                "c:fertilizers": ("Any fertilizer", "minecraft:bone_meal"),
                "minecraft:fishes": ("Any fish", "minecraft:cod"),
            }
            label, representative = tag_names.get(item_id, ("Any " + _title_words(item_id.split(":")[-1].replace("/", " ").replace("_", " ")), ""))
            return {"item_id": representative, "condition_id": "#" + item_id,
                    "display_name": label, "icon_url": ""}
        resolved = item_catalog.resolve({"items": item_id, "components": components})
        resolved.update(item_id=item_id, display_name=resolved.get("display_name") or _translate_item_name(item_id, translations), icon_url="")
        return resolved

    populate_item_features(species_rows, form_resolver, resources, translations, item_meta,
                           dex_form_aliases, known_species_lookup)
    known_species_names = {
        species_id: _norm_text(row.get("species_name")) or _clean_species_name(species_id)
        for (species_id, form_id), row in species_rows.items()
    }
    _resolve_species_relationship_ids(species_rows, known_species_lookup)
    for row in species_rows.values():
        evolutions = _load_json_dict_list(row.get("evolutions_json", "[]"))
        for evolution in evolutions:
            for requirement in evolution.get("requirements", []):
                for key in ("requiredContext", "itemCondition"):
                    if key == "requiredContext" and evolution.get("method") != "Item Interact" and requirement.get("variant") != "item_interact":
                        continue
                    if requirement.get(key):
                        meta = item_meta(requirement[key])
                        if meta:
                            requirement["__item_" + key] = meta
                            requirement["__display_" + key] = meta["display_name"]
            target_species = evolution.get("target_species_id", "")
            if evolution.get("target_query"):
                resolved = form_resolver.resolve_spawn(target_species, {"pokemon": evolution["target_query"]}, "Base")
            else:
                resolved = form_resolver.resolve(target_species, evolution.get("target_form_name", "Base"))
            if resolved:
                evolution["target_form_name"] = resolved[0]
        row["evolutions_json"] = _json_dumps(evolutions)
        row["evolution_methods"] = _evolutions_to_text(evolutions)
        row["_evolution_learnable_move_targets"] = _evolution_learnable_move_targets(evolutions)
    _apply_evolution_learnable_moves(species_rows)
    pokedex_regions = _collect_pokedex_regions(
        search_root,
        translations,
        dex_form_aliases,
        known_species_lookup,
    )
    spawn_index = _collect_spawn_index(
        search_root,
        dex_form_aliases,
        species_form_aspect_aliases,
        species_form_token_aliases,
        known_species_lookup,
        known_species_names,
        translations,
        form_resolver,
    )

    # Species data defines forms. Spawns and asset resolver labels only refer
    # to those forms and must never manufacture additional dex entries.
    all_keys = set(species_rows.keys())
    rows: List[Dict[str, Any]] = []

    for key in all_keys:
        species_id = key[0]
        species_name = species_id
        form_name = "Base" if key[1] == "base" else key[1].title()

        base = species_rows.get(key, {})
        base_species = species_rows.get((key[0], "base"), {}) if key[1] != "base" else {}
        details = base if base else base_species
        spawn = spawn_index.get(key, {})
        region = pokedex_regions.get(key, {})
        if not region and key[1] != "base":
            region = pokedex_regions.get((key[0], "base"), {})
        row_form_name = base.get("form_name", form_name)
        resolver_alias_values = (
            resolver_form_aliases.get(key, set())
            if _norm_text(row_form_name).lower() != "base"
            else set()
        )

        rarity_weights = spawn.get("rarity_weights", [])
        raw_species_payloads = details.get("_raw_species_payloads", [])
        raw_form_payloads = details.get("_raw_form_payloads", [])
        measurement_species_payloads = base_species.get("_raw_species_payloads", []) + raw_species_payloads
        row_species_id = details.get("species_id", species_id)
        row_species_name = details.get("species_name", species_name)
        row_reference_ids = sorted({_species_id(value) for value in details.get("_species_reference_ids", []) if _species_id(value)})
        row = {
            "species_id": row_species_id,
            "species_reference_ids_json": _json_dumps(row_reference_ids),
            "species_name": row_species_name,
            "species_display_name": _translate_species_display_name(row_species_id, translations, row_species_name),
            "form_name": row_form_name,
            "form_order": base.get("form_order", 0),
            "form_is_default": base.get("form_is_default", False),
            "form_aliases_json": _merge_form_aliases_json(
                base.get("form_aliases_json", "[]"),
                resolver_alias_values,
                row_form_name,
            ),
            "dex_number": details.get("dex_number", ""),
            "region_id": region.get("region_id", ""),
            "region": region.get("region", ""),
            "type_1": details.get("type_1", ""),
            "type_2": details.get("type_2", ""),
            "ability_1": details.get("ability_1", ""),
            "ability_2": details.get("ability_2", ""),
            "hidden_ability": details.get("hidden_ability", ""),
            "moves": details.get("moves", ""),
            "moves_level": details.get("moves_level", ""),
            "moves_tm": details.get("moves_tm", ""),
            "moves_egg": details.get("moves_egg", ""),
            "moves_tutor": details.get("moves_tutor", ""),
            "moves_other": details.get("moves_other", ""),
            "moves_level_json": details.get("moves_level_json", "[]"),
            "moves_tm_json": details.get("moves_tm_json", "[]"),
            "moves_egg_json": details.get("moves_egg_json", "[]"),
            "moves_tutor_json": details.get("moves_tutor_json", "[]"),
            "moves_other_json": details.get("moves_other_json", "[]"),
            "drops_json": details.get("drops_json", "[]"),
            "item_cosmetics_json": details.get("item_cosmetics_json", "[]"),
            "interactions_json": details.get("interactions_json", "[]"),
            "evolution_methods": details.get("evolution_methods", ""),
            "evolutions_json": details.get("evolutions_json", "[]"),
            "stat_hp": details.get("stat_hp", ""),
            "stat_attack": details.get("stat_attack", ""),
            "stat_defense": details.get("stat_defense", ""),
            "stat_special_attack": details.get("stat_special_attack", ""),
            "stat_special_defense": details.get("stat_special_defense", ""),
            "stat_speed": details.get("stat_speed", ""),
            "biomes": _join_sorted(spawn.get("biomes", set())),
            "rarity": _weight_to_rarity(rarity_weights),
            "description": details.get("description", ""),
            "description_key": details.get("description_key", ""),
            "image_url": "",
            "spawn_contexts": _join_sorted(spawn.get("contexts", set())),
            "spawn_buckets": _join_sorted(spawn.get("buckets", set())),
            "spawn_weight_avg": f"{(sum(rarity_weights) / len(rarity_weights)):.2f}" if rarity_weights else "",
            "spawn_sources": _join_sorted(spawn.get("spawn_sources", set())),
            "species_sources": _join_sorted(details.get("_species_sources", set())),
            "spawn_entries_json": _json_dumps(spawn.get("spawn_entries", [])),
            "ride_styles_json": _ride_styles_json_from_payloads(raw_species_payloads, raw_form_payloads),
            "ride_seats": _ride_seats_from_payloads(raw_species_payloads, raw_form_payloads),
            "height": _measurement_from_payloads(measurement_species_payloads, raw_form_payloads, "height"),
            "weight": _measurement_from_payloads(measurement_species_payloads, raw_form_payloads, "weight"),
            "raw_species_payloads_json": _json_dumps(
                [json.loads(v) for v in raw_species_payloads if v]
            ),
            "raw_form_payloads_json": _json_dumps(
                [json.loads(v) for v in raw_form_payloads if v]
            ),
            "raw_spawn_entries_json": _json_dumps(spawn.get("spawn_entries", [])),
        }
        if details.get("_interaction_appearance"):
            matches = [(aspects, source, texture, layer) for aspects, source, texture, layer in visual_textures[species_id]
                       if aspects and aspects.issubset(details.get("_form_aspects", set()))]
            if matches:
                _, source, texture, layer = max(matches, key=lambda match: len(match[0]))
                row["_appearance_texture"] = (source, texture)
                if layer:
                    row["_appearance_layer_textures"] = visual_layer_textures[species_id][layer]

        # Exclude canonical/base entries that have no type assigned. This prevents
        # spawn-only placeholder species rows (e.g., compact ID mismatches) from
        # surfacing as duplicate entries. Forms are intentionally not filtered here.
        is_base_form = _norm_text(row.get("form_name")).lower() == "base"
        has_type = bool(_norm_text(row.get("type_1")) or _norm_text(row.get("type_2")))
        if is_base_form and not has_type:
            continue

        rows.append(row)

    rows.sort(key=lambda r: ((r.get("species_display_name") or r["species_name"]).lower(), r["form_name"].lower()))
    return rows


def enrich_interaction_appearance_models(rows, models_root: Path) -> int:
    """Reuse existing glTF geometry for verified texture-only styles/layers."""
    from PIL import Image

    texture_cache = {}
    slot_cache = {}
    def read_texture(reference):
        if reference not in texture_cache:
            source, texture = reference
            asset_key = _texture_asset_key(texture.removesuffix(".png"))
            if "!/" in source:
                archive, _ = source.split("!/", 1)
                with zipfile.ZipFile(archive) as pack:
                    texture_cache[reference] = pack.read(asset_key)
            else:
                pack_root = re.split(r"[/\\]assets[/\\]", source, maxsplit=1)[0]
                texture_cache[reference] = (Path(pack_root) / asset_key).read_bytes()
        return texture_cache[reference]

    def pixels(data):
        with Image.open(io.BytesIO(data)) as image:
            # Exporters may clear RGB in fully transparent pixels. Compare
            # visible content so that invisible encoder differences do not
            # prevent a verified layer match.
            normalized = Image.new("RGBA", image.size)
            normalized.alpha_composite(image.convert("RGBA"))
            return image.size, hashlib.sha256(normalized.tobytes()).digest()

    written = 0
    for row in rows:
        reference = row.get("_appearance_texture")
        if not reference:
            continue
        species = row["species_id"]
        bases = list(models_root.rglob(species + ".gltf"))
        if len(bases) != 1:
            continue
        base = bases[0]
        suffix = re.sub(r"[^a-z0-9]+", "_", row["form_name"].lower()).strip("_")
        output = base.with_name(species + "_" + suffix + ".gltf")
        try:
            if output.exists() and not json.loads(output.read_text(encoding="utf-8")).get("asset", {}).get("extras", {}).get("dexInteractionAppearance"):
                continue
            model = json.loads(base.read_text(encoding="utf-8"))
            images = model.get("images", [])
            candidates = tuple(row.get("_appearance_layer_textures", []))
            if candidates:
                cache_key = str(base), candidates
                if cache_key not in slot_cache:
                    fingerprints = [(pixels(base64.b64decode(image["uri"].split(",", 1)[1])), index)
                                    for index, image in enumerate(images) if image.get("uri", "").startswith("data:image/")]
                    image_pixels = {value: index for value, index in fingerprints
                                    if sum(other == value for other, _ in fingerprints) == 1}
                    indices = {image_pixels[value] for candidate in candidates
                               if (value := pixels(read_texture(candidate))) in image_pixels}
                    if not indices:
                        # Some exports use the pack's neutral layer template
                        # instead of the default colour. Verify that image too.
                        for source in {reference[0] for reference in candidates}:
                            prefix = os.path.commonprefix([texture for origin, texture in candidates if origin == source])
                            if not prefix.endswith(("_", "-")):
                                continue
                            try:
                                value = pixels(read_texture((source, prefix + "template.png")))
                            except (OSError, KeyError):
                                continue
                            if value in image_pixels:
                                indices.add(image_pixels[value])
                    slot_cache[cache_key] = indices.pop() if len(indices) == 1 else None
                index = slot_cache[cache_key]
                if index is None:
                    continue
            elif len(images) == 1:
                index = 0
            else:
                continue
            texture_bytes = read_texture(reference)
            model["images"][index] = {"mimeType": "image/png", "uri": "data:image/png;base64," + base64.b64encode(texture_bytes).decode("ascii")}
            model.setdefault("asset", {}).setdefault("extras", {})["dexInteractionAppearance"] = True
            output.write_text(json.dumps(model, separators=(",", ":")), encoding="utf-8")
            written += 1
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
            print(f"[WARN] Could not prepare appearance model for {species} ({row['form_name']}): {exc}")
    return written


class _ItemAssetIndex:
    def __init__(self) -> None:
        self.locators: Dict[str, Tuple[str, str, str, str]] = {}
        self._archives: Dict[str, zipfile.ZipFile] = {}
        self.archive_indexes: Dict[str, Dict[str, Any]] = {}
        self._trace: Optional[Dict[str, str]] = None

    @staticmethod
    def _is_relevant(asset_key: str) -> bool:
        key = asset_key.lower()
        if not key.startswith("assets/"):
            return False
        return (
            ("/items/" in key and key.endswith(".json"))
            or ("/models/item/" in key and key.endswith(".json"))
            or ("/models/block/" in key and key.endswith(".json"))
            or ("/textures/item/" in key and key.endswith(".png"))
            or ("/textures/block/" in key and key.endswith(".png"))
        )

    def _add(self, asset_key: str, locator: Tuple[str, str, str, str]) -> None:
        normalized = asset_key.replace("\\", "/").lstrip("/").lower()
        if self._is_relevant(normalized):
            self.locators.setdefault(normalized, locator)

    def add_filesystem_root(self, asset_root: Path) -> None:
        try:
            resolved_root = asset_root.resolve()
        except OSError:
            return
        if resolved_root.name.lower() != "assets" or not resolved_root.is_dir():
            return
        for path in resolved_root.rglob("*"):
            if not path.is_file() or _should_skip_source_path(path):
                continue
            if path.suffix.lower() not in {".json", ".png"}:
                continue
            try:
                relative_path = path.relative_to(resolved_root)
            except ValueError:
                continue
            asset_key = f"assets/{relative_path.as_posix()}"
            try:
                stat = path.stat()
            except OSError:
                continue
            source = str(path.resolve())
            fingerprint = f"file:{source.lower()}:{int(stat.st_mtime_ns)}:{int(stat.st_size)}"
            self._add(asset_key, ("file", source, "", fingerprint))

    def add_filesystem(self, search_root: Path) -> None:
        for asset_root in _discover_item_filesystem_asset_roots(search_root, full_scan=True):
            self.add_filesystem_root(asset_root)

    def add_archive(self, archive_path: Path, cached_index: Optional[Dict[str, Any]] = None) -> None:
        if _should_skip_source_path(archive_path):
            return
        try:
            resolved_path = archive_path.resolve()
            stat = resolved_path.stat()
        except OSError:
            return
        source = str(resolved_path)
        signature = [int(stat.st_mtime_ns), int(stat.st_size)]
        cached_entries = cached_index.get("entries") if isinstance(cached_index, dict) else None
        if (
            isinstance(cached_index, dict)
            and cached_index.get("signature") == signature
            and isinstance(cached_entries, list)
        ):
            valid_entries: List[List[Any]] = []
            for entry in cached_entries:
                if not isinstance(entry, list) or len(entry) != 5:
                    continue
                asset_key, member, crc, file_size, compress_size = entry
                try:
                    crc_value = int(crc)
                    file_size_value = int(file_size)
                    compress_size_value = int(compress_size)
                except (TypeError, ValueError):
                    continue
                normalized_key = str(asset_key).replace("\\", "/").lstrip("/").lower()
                fingerprint = (
                    f"zip:{source.lower()}:{signature[0]}:{signature[1]}:"
                    f"{crc_value}:{file_size_value}:{compress_size_value}"
                )
                self._add(normalized_key, ("zip", source, str(member), fingerprint))
                valid_entries.append(
                    [normalized_key, str(member), crc_value, file_size_value, compress_size_value]
                )
            self.archive_indexes[source] = {"signature": signature, "entries": valid_entries}
            return

        indexed_entries: List[List[Any]] = []
        try:
            with zipfile.ZipFile(resolved_path, "r") as archive:
                for info in archive.infolist():
                    normalized_key = info.filename.replace("\\", "/").lstrip("/").lower()
                    if info.is_dir() or not self._is_relevant(normalized_key):
                        continue
                    fingerprint = (
                        f"zip:{source.lower()}:{signature[0]}:{signature[1]}:"
                        f"{int(info.CRC)}:{int(info.file_size)}:{int(info.compress_size)}"
                    )
                    self._add(normalized_key, ("zip", source, info.filename, fingerprint))
                    indexed_entries.append(
                        [
                            normalized_key,
                            info.filename,
                            int(info.CRC),
                            int(info.file_size),
                            int(info.compress_size),
                        ]
                    )
        except (OSError, zipfile.BadZipFile):
            indexed_entries = []
        self.archive_indexes[source] = {"signature": signature, "entries": indexed_entries}

    def begin_trace(self) -> None:
        self._trace = {}

    def end_trace(self) -> List[Dict[str, str]]:
        trace = self._trace or {}
        self._trace = None
        return [
            {"asset_key": asset_key, "fingerprint": fingerprint}
            for asset_key, fingerprint in sorted(trace.items())
        ]

    def fingerprint(self, asset_key: str) -> str:
        normalized = asset_key.replace("\\", "/").lstrip("/").lower()
        locator = self.locators.get(normalized)
        return locator[3] if locator is not None else "<missing>"

    def dependencies_match(self, dependencies: Any) -> bool:
        if not isinstance(dependencies, list) or not dependencies:
            return False
        for dependency in dependencies:
            if not isinstance(dependency, dict):
                return False
            asset_key = _norm_text(dependency.get("asset_key")).lower()
            fingerprint = _norm_text(dependency.get("fingerprint"))
            if not asset_key or not fingerprint or self.fingerprint(asset_key) != fingerprint:
                return False
        return True

    def inventory_signature(self) -> str:
        digest = hashlib.sha256()
        for asset_key, locator in sorted(self.locators.items()):
            digest.update(asset_key.encode("utf-8"))
            digest.update(b"\0")
            digest.update(locator[3].encode("utf-8"))
            digest.update(b"\n")
        return digest.hexdigest()

    def read_bytes(self, asset_key: str) -> Optional[bytes]:
        normalized = asset_key.replace("\\", "/").lstrip("/").lower()
        locator = self.locators.get(normalized)
        if self._trace is not None:
            self._trace[normalized] = locator[3] if locator is not None else "<missing>"
        if locator is None:
            return None
        kind, source, member, _fingerprint = locator
        try:
            if kind == "file":
                return Path(source).read_bytes()
            archive = self._archives.get(source)
            if archive is None:
                archive = zipfile.ZipFile(source, "r")
                self._archives[source] = archive
            return archive.read(member)
        except (OSError, KeyError, zipfile.BadZipFile):
            return None

    def read_json(self, asset_key: str) -> Optional[Dict[str, Any]]:
        raw = self.read_bytes(asset_key)
        if raw is None:
            return None
        return _read_json_text(_decode_bytes(raw), asset_key)

    def close(self) -> None:
        for archive in self._archives.values():
            try:
                archive.close()
            except Exception:
                pass
        self._archives.clear()


def _discover_minecraft_client_jars() -> List[Path]:
    appdata = os.environ.get("APPDATA", "").strip()
    if not appdata:
        return []
    versions_root = Path(appdata) / ".minecraft" / "versions"
    if not versions_root.exists():
        return []
    candidates = [
        path
        for path in versions_root.glob("*/*.jar")
        if path.is_file() and path.stat().st_size > 1_000_000
    ]
    candidates.sort(key=lambda path: path.stat().st_mtime_ns, reverse=True)
    return candidates[:3]


def _resource_location(value: Any, default_namespace: str = "minecraft") -> Tuple[str, str]:
    cleaned = _norm_text(value).lower()
    if not cleaned:
        return ("", "")
    if ":" in cleaned:
        namespace, path = cleaned.split(":", 1)
    else:
        namespace, path = default_namespace, cleaned
    return (namespace, path.lstrip("/"))


def _model_asset_key(model_id: str, default_namespace: str = "minecraft") -> str:
    namespace, path = _resource_location(model_id, default_namespace)
    if not namespace or not path:
        return ""
    if path.startswith("models/"):
        path = path.removeprefix("models/")
    return f"assets/{namespace}/models/{path}.json"


def _texture_asset_key(texture_id: str, default_namespace: str = "minecraft") -> str:
    namespace, path = _resource_location(texture_id, default_namespace)
    if not namespace or not path:
        return ""
    if path.startswith("textures/"):
        path = path.removeprefix("textures/")
    return f"assets/{namespace}/textures/{path}.png"


def _first_item_definition_model(value: Any) -> str:
    if isinstance(value, dict):
        model_type = _norm_text(value.get("type")).lower()
        direct = _norm_text(value.get("model"))
        if direct and (not model_type or model_type.endswith(":model")):
            return direct
        for key in ("model", "fallback", "on_false", "on_true"):
            found = _first_item_definition_model(value.get(key))
            if found:
                return found
        for key in ("cases", "entries"):
            child = value.get(key)
            if isinstance(child, list):
                for item in child:
                    found = _first_item_definition_model(item)
                    if found:
                        return found
    elif isinstance(value, list):
        for item in value:
            found = _first_item_definition_model(item)
            if found:
                return found
    return ""


def _merge_item_model_chain(
    assets: _ItemAssetIndex,
    model_id: str,
    default_namespace: str,
    seen: Optional[set[str]] = None,
) -> Dict[str, Any]:
    seen = seen or set()
    asset_key = _model_asset_key(model_id, default_namespace)
    if not asset_key or asset_key in seen:
        return {}
    seen.add(asset_key)
    payload = assets.read_json(asset_key)
    if payload is None:
        return {"_terminal_parent": model_id}

    namespace = asset_key.split("/", 2)[1]
    merged: Dict[str, Any] = {}
    parent = _norm_text(payload.get("parent"))
    if parent:
        merged.update(_merge_item_model_chain(assets, parent, namespace, seen))
    for key, value in payload.items():
        if key == "textures" and isinstance(value, dict):
            textures = dict(merged.get("textures", {})) if isinstance(merged.get("textures"), dict) else {}
            textures.update(value)
            merged["textures"] = textures
        elif key == "display" and isinstance(value, dict):
            display = dict(merged.get("display", {})) if isinstance(merged.get("display"), dict) else {}
            display.update(value)
            merged["display"] = display
        else:
            merged[key] = value
    merged["_namespace"] = namespace
    return merged


def _resolve_model_texture(model: Dict[str, Any], token: Any) -> str:
    value = _norm_text(token)
    textures = model.get("textures") if isinstance(model.get("textures"), dict) else {}
    seen: set[str] = set()
    while value.startswith("#"):
        key = value[1:]
        if key in seen:
            return ""
        seen.add(key)
        value = _norm_text(textures.get(key))
    return value


def _rotate_point(
    point: Tuple[float, float, float],
    origin: Tuple[float, float, float],
    axis: str,
    angle_degrees: float,
) -> Tuple[float, float, float]:
    if not angle_degrees:
        return point
    x, y, z = (point[0] - origin[0], point[1] - origin[1], point[2] - origin[2])
    radians = math.radians(angle_degrees)
    cosine, sine = math.cos(radians), math.sin(radians)
    if axis == "x":
        y, z = y * cosine - z * sine, y * sine + z * cosine
    elif axis == "z":
        x, y = x * cosine - y * sine, x * sine + y * cosine
    else:
        x, z = x * cosine + z * sine, -x * sine + z * cosine
    return (x + origin[0], y + origin[1], z + origin[2])


def _project_item_point(point: Tuple[float, float, float]) -> Tuple[float, float, float]:
    x, y, z = point
    projected_x = (x - z) * 0.8660254038
    projected_y = (x + z) * 0.5 - y
    depth = x + z + y * 0.05
    return (projected_x, projected_y, depth)


def _default_item_face_uv(
    direction: str,
    start: Tuple[float, float, float],
    end: Tuple[float, float, float],
) -> List[float]:
    x1, y1, z1 = start
    x2, y2, z2 = end
    return {
        "down": [x1, 16.0 - z2, x2, 16.0 - z1],
        "up": [x1, z1, x2, z2],
        "north": [16.0 - x2, 16.0 - y2, 16.0 - x1, 16.0 - y1],
        "south": [x1, 16.0 - y2, x2, 16.0 - y1],
        "west": [z1, 16.0 - y2, z2, 16.0 - y1],
        "east": [16.0 - z2, 16.0 - y2, 16.0 - z1, 16.0 - y1],
    }.get(direction, [0.0, 0.0, 16.0, 16.0])


def _item_face_source_points(
    direction: str,
    width: int,
    height: int,
) -> List[Tuple[float, float]]:
    canonical_corners = [
        (0.0, 0.0),
        (float(width - 1), 0.0),
        (float(width - 1), float(height - 1)),
        (0.0, float(height - 1)),
    ]
    # face_vertices is ordered for polygon drawing rather than Minecraft's UV axes.
    # Map each face back to texture top-left/top-right/bottom-right/bottom-left.
    corner_order = {
        "down": (3, 2, 1, 0),
        "up": (0, 3, 2, 1),
        "north": (2, 1, 0, 3),
        "south": (3, 2, 1, 0),
        "west": (3, 2, 1, 0),
        "east": (2, 1, 0, 3),
    }.get(direction, (0, 1, 2, 3))
    return [canonical_corners[index] for index in corner_order]


def _triangle_affine_coefficients(
    destination: List[Tuple[float, float]],
    source: List[Tuple[float, float]],
) -> Optional[Tuple[float, float, float, float, float, float]]:
    (x1, y1), (x2, y2), (x3, y3) = destination
    determinant = x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2)
    if abs(determinant) < 1e-8:
        return None

    def solve(v1: float, v2: float, v3: float) -> Tuple[float, float, float]:
        a = (v1 * (y2 - y3) + v2 * (y3 - y1) + v3 * (y1 - y2)) / determinant
        b = (v1 * (x3 - x2) + v2 * (x1 - x3) + v3 * (x2 - x1)) / determinant
        c = (
            v1 * (x2 * y3 - x3 * y2)
            + v2 * (x3 * y1 - x1 * y3)
            + v3 * (x1 * y2 - x2 * y1)
        ) / determinant
        return (a, b, c)

    u = solve(source[0][0], source[1][0], source[2][0])
    v = solve(source[0][1], source[1][1], source[2][1])
    return (u[0], u[1], u[2], v[0], v[1], v[2])


def _render_item_model_icon(
    assets: _ItemAssetIndex,
    model: Dict[str, Any],
    out_path: Path,
    size: int = 96,
) -> bool:
    try:
        from PIL import Image, ImageDraw, ImageEnhance, ImageOps
    except ImportError:
        return False

    elements = model.get("elements")
    if not isinstance(elements, list) or not elements:
        return False

    face_vertices = {
        "down": (0, 1, 5, 4),
        "up": (3, 7, 6, 2),
        "north": (0, 3, 2, 1),
        "south": (4, 5, 6, 7),
        "west": (0, 4, 7, 3),
        "east": (1, 2, 6, 5),
    }
    face_shading = {"up": 1.0, "down": 0.5, "north": 0.68, "south": 0.78, "west": 0.72, "east": 0.88}
    polygons: List[Dict[str, Any]] = []
    namespace = _norm_text(model.get("_namespace")) or "minecraft"

    for element in elements:
        if not isinstance(element, dict):
            continue
        start = element.get("from")
        end = element.get("to")
        if not isinstance(start, list) or not isinstance(end, list) or len(start) < 3 or len(end) < 3:
            continue
        try:
            x1, y1, z1 = (float(start[0]), float(start[1]), float(start[2]))
            x2, y2, z2 = (float(end[0]), float(end[1]), float(end[2]))
        except Exception:
            continue
        vertices = [
            (x1, y1, z1),
            (x2, y1, z1),
            (x2, y2, z1),
            (x1, y2, z1),
            (x1, y1, z2),
            (x2, y1, z2),
            (x2, y2, z2),
            (x1, y2, z2),
        ]
        rotation = element.get("rotation") if isinstance(element.get("rotation"), dict) else {}
        origin_raw = rotation.get("origin") if isinstance(rotation.get("origin"), list) else [8, 8, 8]
        try:
            origin = (float(origin_raw[0]), float(origin_raw[1]), float(origin_raw[2]))
            angle = float(rotation.get("angle") or 0)
        except Exception:
            origin, angle = (8.0, 8.0, 8.0), 0.0
        axis = _norm_text(rotation.get("axis")).lower() or "y"
        if angle:
            vertices = [_rotate_point(vertex, origin, axis, angle) for vertex in vertices]

        faces = element.get("faces") if isinstance(element.get("faces"), dict) else {}
        for direction, face in faces.items():
            if direction not in face_vertices or not isinstance(face, dict):
                continue
            texture_id = _resolve_model_texture(model, face.get("texture"))
            texture_key = _texture_asset_key(texture_id, namespace)
            texture_bytes = assets.read_bytes(texture_key)
            if texture_bytes is None:
                continue
            projected = [_project_item_point(vertices[index]) for index in face_vertices[direction]]
            face_uv = face.get("uv")
            if not isinstance(face_uv, list) or len(face_uv) < 4:
                face_uv = _default_item_face_uv(direction, (x1, y1, z1), (x2, y2, z2))
            polygons.append(
                {
                    "points": projected,
                    "depth": sum(point[2] for point in projected) / len(projected),
                    "texture": texture_bytes,
                    "uv": face_uv,
                    "uv_rotation": face.get("rotation", 0),
                    "direction": direction,
                    "shade": face_shading.get(direction, 0.8),
                }
            )
    if not polygons:
        return False

    all_points = [point for polygon in polygons for point in polygon["points"]]
    min_x = min(point[0] for point in all_points)
    max_x = max(point[0] for point in all_points)
    min_y = min(point[1] for point in all_points)
    max_y = max(point[1] for point in all_points)
    width = max(1e-6, max_x - min_x)
    height = max(1e-6, max_y - min_y)
    scale = min((size * 0.78) / width, (size * 0.78) / height)
    offset_x = (size - width * scale) / 2 - min_x * scale
    offset_y = (size - height * scale) / 2 - min_y * scale

    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    for polygon in sorted(polygons, key=lambda item: item["depth"]):
        points = [(point[0] * scale + offset_x, point[1] * scale + offset_y) for point in polygon["points"]]
        try:
            texture = Image.open(io.BytesIO(polygon["texture"])).convert("RGBA")
        except Exception:
            continue
        uv = polygon.get("uv")
        if isinstance(uv, list) and len(uv) >= 4:
            try:
                left = int(round(float(uv[0]) / 16 * texture.width))
                top = int(round(float(uv[1]) / 16 * texture.height))
                right = int(round(float(uv[2]) / 16 * texture.width))
                bottom = int(round(float(uv[3]) / 16 * texture.height))
                texture = texture.crop((min(left, right), min(top, bottom), max(left, right), max(top, bottom)))
                if right < left:
                    texture = ImageOps.mirror(texture)
                if bottom < top:
                    texture = ImageOps.flip(texture)
            except Exception:
                pass
        if texture.width < 1 or texture.height < 1:
            continue
        try:
            uv_rotation = int(round(float(polygon.get("uv_rotation") or 0) / 90.0)) % 4
        except Exception:
            uv_rotation = 0
        if uv_rotation == 1:
            texture = texture.transpose(Image.Transpose.ROTATE_270)
        elif uv_rotation == 2:
            texture = texture.transpose(Image.Transpose.ROTATE_180)
        elif uv_rotation == 3:
            texture = texture.transpose(Image.Transpose.ROTATE_90)
        texture = ImageEnhance.Brightness(texture).enhance(float(polygon["shade"]))
        source_points = _item_face_source_points(
            _norm_text(polygon.get("direction")).lower(),
            texture.width,
            texture.height,
        )
        for indices in ((0, 1, 2), (0, 2, 3)):
            destination_triangle = [points[index] for index in indices]
            source_triangle = [source_points[index] for index in indices]
            coefficients = _triangle_affine_coefficients(destination_triangle, source_triangle)
            if coefficients is None:
                continue
            transformed = texture.transform(
                (size, size),
                Image.Transform.AFFINE,
                coefficients,
                resample=Image.Resampling.BILINEAR,
            )
            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).polygon(destination_triangle, fill=255)
            if transformed.getchannel("A").getextrema() != (255, 255):
                from PIL import ImageChops

                mask = ImageChops.multiply(mask, transformed.getchannel("A"))
            canvas.alpha_composite(Image.composite(transformed, Image.new("RGBA", (size, size)), mask))

    if canvas.getbbox() is None:
        return False
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="PNG", optimize=True)
    return True


def _write_item_icon_candidate(
    assets: _ItemAssetIndex,
    item_id: str,
    out_path: Path,
    custom_model_data: Any = None,
    item_model: str = "",
) -> bool:
    namespace, item_path = _resource_location(item_id)
    if not namespace or not item_path:
        return False

    definition_key = f"assets/{namespace}/items/{item_path}.json"
    definition = assets.read_json(definition_key)
    model_id = item_model or (_first_item_definition_model(definition) if definition else "")
    if not model_id:
        model_id = f"{namespace}:item/{item_path}"
    model = _merge_item_model_chain(assets, model_id, namespace)
    selected = ""
    if custom_model_data is not None and not item_model:
        for override in model.get("overrides", []):
            predicate = override.get("predicate", {})
            if set(predicate) != {"custom_model_data"}:
                continue
            try:
                if float(custom_model_data) >= float(predicate["custom_model_data"]):
                    selected = override.get("model", "")
            except (ValueError, TypeError):
                continue
        if selected:
            model = _merge_item_model_chain(assets, selected, namespace)

    for layer_key in ("layer0",):
        texture_id = _resolve_model_texture(model, f"#{layer_key}")
        if not texture_id:
            continue
        texture_bytes = assets.read_bytes(_texture_asset_key(texture_id, namespace))
        if texture_bytes is None:
            continue
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(texture_bytes)
        return True

    if _render_item_model_icon(assets, model, out_path):
        return True

    if selected or item_model:
        return False

    for direct_path in (f"item/{item_path}", f"block/{item_path}"):
        texture_bytes = assets.read_bytes(_texture_asset_key(f"{namespace}:{direct_path}", namespace))
        if texture_bytes is None:
            continue
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(texture_bytes)
        return True
    return False


def _write_item_icon(
    assets: _ItemAssetIndex,
    item_id: str,
    out_path: Path,
    custom_model_data: Any = None,
    item_model: str = "",
) -> bool:
    normalized = _normalize_item_id(item_id)
    if not normalized:
        return False
    namespace, item_path = normalized.split(":", 1)
    legacy_minecraft_aliases = {
        "eye_of_ender": "ender_eye",
        "raw_salmon": "salmon",
        "turtle_scute": "scute",
        "warped_mushroom": "warped_fungus",
    }
    candidates = [normalized]
    alias = legacy_minecraft_aliases.get(item_path)
    if alias:
        candidates.append(f"minecraft:{alias}")
    if namespace != "minecraft":
        candidates.append(f"minecraft:{item_path}")
    for candidate in candidates:
        if _write_item_icon_candidate(assets, candidate, out_path, custom_model_data, item_model):
            return True
    return False


def _empty_item_asset_cache(search_root: Path) -> Dict[str, Any]:
    return {
        "schema_version": ITEM_ASSET_CACHE_SCHEMA_VERSION,
        "search_root": str(search_root.resolve()),
        "filesystem_asset_roots": [],
        "archive_indexes": {},
        "items": {},
    }


def _load_item_asset_cache(cache_path: Optional[Path], search_root: Path) -> Dict[str, Any]:
    empty = _empty_item_asset_cache(search_root)
    if cache_path is None or not cache_path.exists():
        return empty
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        print(f"[WARN] Ignoring unreadable item asset cache: {cache_path}")
        return empty
    if not isinstance(payload, dict) or payload.get("schema_version") != ITEM_ASSET_CACHE_SCHEMA_VERSION:
        print(f"[INFO] Rebuilding item asset cache with schema {ITEM_ASSET_CACHE_SCHEMA_VERSION}.")
        return empty
    try:
        cached_root = str(Path(_norm_text(payload.get("search_root"))).resolve())
    except Exception:
        return empty
    if cached_root.lower() != str(search_root.resolve()).lower():
        print("[INFO] Item asset cache belongs to a different search root; rebuilding it.")
        return empty
    if not isinstance(payload.get("archive_indexes"), dict) or not isinstance(payload.get("items"), dict):
        print(f"[WARN] Ignoring malformed item asset cache: {cache_path}")
        return empty
    return payload


def _write_item_asset_cache(cache_path: Optional[Path], payload: Dict[str, Any]) -> None:
    if cache_path is None:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = cache_path.with_name(f"{cache_path.name}.tmp")
        temporary_path.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary_path.replace(cache_path)
    except OSError as exc:
        print(f"[WARN] Could not write item asset cache {cache_path}: {exc}")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _cached_item_icon_is_valid(
    record: Any,
    assets: _ItemAssetIndex,
    output_path: Path,
    inventory_signature: str,
) -> Tuple[bool, bool]:
    if not isinstance(record, dict) or record.get("renderer_version") != ITEM_ICON_RENDERER_VERSION:
        return (False, False)
    success = record.get("success") is True
    if success:
        expected_hash = _norm_text(record.get("output_sha256")).lower()
        try:
            output_exists = output_path.is_file() and output_path.stat().st_size > 0
        except OSError:
            output_exists = False
        if not expected_hash or not output_exists:
            return (False, False)
        if _sha256_file(output_path) != expected_hash:
            return (False, False)
        if not assets.dependencies_match(record.get("dependencies")):
            return (False, False)
        return (True, True)
    if record.get("success") is False and record.get("inventory_signature") == inventory_signature:
        return (True, False)
    return (False, False)


def enrich_drop_icons(
    rows: List[Dict[str, Any]],
    search_root: Path,
    icon_out_dir: Path,
    minecraft_client_jars: Optional[List[Path]] = None,
    cache_path: Optional[Path] = None,
    refresh_cache: bool = False,
) -> Tuple[int, int]:
    drops_by_item: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    row_drops: List[Tuple[Dict[str, Any], str, List[Dict[str, Any]]]] = []
    for row in rows:
        item_refs = []
        for column in ("drops_json", "item_cosmetics_json", "interactions_json", "evolutions_json"):
            values = _load_json_dict_list(row.get(column, "[]"))
            row_drops.append((row, column, values))
            if column == "evolutions_json":
                for evolution in values:
                    for requirement in evolution.get("requirements", []):
                        item_refs.extend(value for key, value in requirement.items()
                                         if key.startswith("__item_") and isinstance(value, dict))
            elif column != "interactions_json":
                item_refs.extend(values)
            else:
                for interaction in values:
                    item_refs.extend(interaction.get("inputs", []))
                    item_refs.extend(o for o in interaction.get("outputs", []) if o.get("kind") == "item")
                    if interaction.get("cosmetic"):
                        item_refs.append(interaction["cosmetic"])
        for drop in item_refs:
            item_id = _normalize_item_id(drop.get("item_id"))
            if item_id:
                drop["icon_url"] = ""
                presentation = {key: drop[key] for key in ("custom_model_data", "item_model") if key in drop}
                suffix = "__" + hashlib.sha256(_json_dumps(presentation).encode()).hexdigest()[:12] if presentation else ""
                drops_by_item[item_id + suffix].append(drop)
    if not drops_by_item:
        return (0, 0)

    cache_payload = (
        _empty_item_asset_cache(search_root)
        if refresh_cache
        else _load_item_asset_cache(cache_path, search_root)
    )
    cached_archive_indexes = cache_payload.get("archive_indexes", {})
    cached_items = cache_payload.get("items", {})
    cached_asset_roots = cache_payload.get("filesystem_asset_roots", [])
    full_asset_discovery = (
        refresh_cache
        or not cached_items
        or any(item_id not in cached_items for item_id in drops_by_item)
    )
    assets = _ItemAssetIndex()
    try:
        filesystem_asset_roots = _discover_item_filesystem_asset_roots(
            search_root,
            cached_asset_roots,
            full_scan=full_asset_discovery,
        )
        for asset_root in filesystem_asset_roots:
            assets.add_filesystem_root(asset_root)
        archive_paths: List[Path] = _discover_item_archive_paths(
            search_root,
            cached_archive_indexes,
            full_scan=full_asset_discovery,
        )
        archive_paths.extend(minecraft_client_jars or _discover_minecraft_client_jars())
        seen_archives: set[str] = set()
        for jar_path in archive_paths:
            if not jar_path.exists():
                continue
            try:
                archive_key = str(jar_path.resolve())
            except OSError:
                continue
            archive_identity = archive_key.lower()
            if archive_identity in seen_archives:
                continue
            seen_archives.add(archive_identity)
            cached_archive = cached_archive_indexes.get(archive_key)
            if cached_archive is None:
                cached_archive = next(
                    (
                        value
                        for key, value in cached_archive_indexes.items()
                        if str(key).lower() == archive_identity
                    ),
                    None,
                )
            assets.add_archive(jar_path, cached_archive)

        inventory_signature = assets.inventory_signature()
        available_icons = 0
        reused_icons = 0
        generated_icons = 0
        reused_unresolved = 0
        unresolved_icons = 0
        next_item_cache: Dict[str, Dict[str, Any]] = {}
        for cache_key, drop_refs in sorted(drops_by_item.items()):
            item_id = drop_refs[0]["item_id"]
            namespace, item_path = cache_key.split(":", 1)
            relative_path = Path(namespace) / f"{item_path}.png"
            output_path = icon_out_dir / relative_path
            cached_record = cached_items.get(cache_key)
            cache_valid, cached_success = _cached_item_icon_is_valid(
                cached_record,
                assets,
                output_path,
                inventory_signature,
            )
            if cache_valid:
                next_item_cache[cache_key] = cached_record
                if cached_success:
                    available_icons += 1
                    reused_icons += 1
                    icon_url = "/static/images/items/" + relative_path.as_posix()
                    for drop in drop_refs:
                        drop["icon_url"] = icon_url
                else:
                    reused_unresolved += 1
                continue

            assets.begin_trace()
            generated = False
            try:
                generated = _write_item_icon(assets, item_id, output_path,
                                             drop_refs[0].get("custom_model_data"), drop_refs[0].get("item_model", ""))
            except Exception as exc:
                print(f"[WARN] Failed to generate item icon for {item_id}: {exc}")
            dependencies = assets.end_trace()
            output_hash = _sha256_file(output_path) if generated else ""
            if generated and output_hash:
                available_icons += 1
                generated_icons += 1
                icon_url = "/static/images/items/" + relative_path.as_posix()
                for drop in drop_refs:
                    drop["icon_url"] = icon_url
                next_item_cache[cache_key] = {
                    "renderer_version": ITEM_ICON_RENDERER_VERSION,
                    "success": True,
                    "dependencies": dependencies,
                    "output_sha256": output_hash,
                }
            else:
                unresolved_icons += 1
                next_item_cache[cache_key] = {
                    "renderer_version": ITEM_ICON_RENDERER_VERSION,
                    "success": False,
                    "dependencies": dependencies,
                    "inventory_signature": inventory_signature,
                }

        for row, column, drops in row_drops:
            row[column] = _json_dumps(drops)
        next_cache_payload = {
            "schema_version": ITEM_ASSET_CACHE_SCHEMA_VERSION,
            "search_root": str(search_root.resolve()),
            "filesystem_asset_roots": [str(path.resolve()) for path in filesystem_asset_roots],
            "archive_indexes": assets.archive_indexes,
            "items": next_item_cache,
        }
        _write_item_asset_cache(cache_path, next_cache_payload)
        print(
            "[INFO] Drop item icons: "
            f"{available_icons}/{len(drops_by_item)} available; "
            f"{reused_icons} reused, {generated_icons} generated, "
            f"{reused_unresolved} unchanged unresolved, {unresolved_icons} newly unresolved; "
            f"{'full' if full_asset_discovery else 'targeted'} asset discovery."
        )
        return (available_icons, len(drops_by_item))
    finally:
        assets.close()


def write_index_json(index_payload: Dict[str, Any], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(index_payload, f, ensure_ascii=False, sort_keys=True, indent=2)


def write_website_csv(rows: List[Dict[str, Any]], out_path: Path) -> None:
    website_columns = [
        "species_id",
        "species_name",
        "species_display_name",
        "form_name",
        "form_order",
        "form_is_default",
        "form_aliases_json",
        "dex_number",
        "region_id",
        "region",
        "type_1",
        "type_2",
        "ability_1",
        "ability_2",
        "hidden_ability",
        "moves",
        "moves_level",
        "moves_tm",
        "moves_egg",
        "moves_tutor",
        "moves_other",
        "moves_level_json",
        "moves_tm_json",
        "moves_egg_json",
        "moves_tutor_json",
        "moves_other_json",
        "drops_json",
        "item_cosmetics_json",
        "interactions_json",
        "evolution_methods",
        "evolutions_json",
        "stat_hp",
        "stat_attack",
        "stat_defense",
        "stat_special_attack",
        "stat_special_defense",
        "stat_speed",
        "biomes",
        "rarity",
        "description",
        "description_key",
        "image_url",
        "spawn_contexts",
        "spawn_buckets",
        "spawn_weight_avg",
        "spawn_sources",
        "species_sources",
        "spawn_entries_json",
        "ride_styles_json",
        "ride_seats",
        "height",
        "weight",
    ]
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=website_columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({c: row.get(c, "") for c in website_columns})


def write_full_dump_csv(rows: List[Dict[str, Any]], out_path: Path) -> None:
    full_columns = [
        "species_id",
        "species_reference_ids_json",
        "species_name",
        "species_display_name",
        "form_name",
        "form_order",
        "form_is_default",
        "form_aliases_json",
        "dex_number",
        "region_id",
        "region",
        "type_1",
        "type_2",
        "ability_1",
        "ability_2",
        "hidden_ability",
        "moves",
        "moves_level",
        "moves_tm",
        "moves_egg",
        "moves_tutor",
        "moves_other",
        "moves_level_json",
        "moves_tm_json",
        "moves_egg_json",
        "moves_tutor_json",
        "moves_other_json",
        "drops_json",
        "item_cosmetics_json",
        "interactions_json",
        "evolution_methods",
        "evolutions_json",
        "stat_hp",
        "stat_attack",
        "stat_defense",
        "stat_special_attack",
        "stat_special_defense",
        "stat_speed",
        "biomes",
        "rarity",
        "description",
        "description_key",
        "image_url",
        "spawn_contexts",
        "spawn_buckets",
        "spawn_weight_avg",
        "spawn_sources",
        "species_sources",
        "spawn_entries_json",
        "ride_styles_json",
        "ride_seats",
        "height",
        "weight",
        "raw_species_payloads_json",
        "raw_form_payloads_json",
        "raw_spawn_entries_json",
    ]
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=full_columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({c: row.get(c, "") for c in full_columns})


def main() -> int:
    default_root = r"E:\auto-mcs\Servers\Cobblemon LCC"
    parser = argparse.ArgumentParser(description="Generate website-ready Cobblemon dex CSV.")
    parser.add_argument(
        "search_root",
        nargs="?",
        default=default_root,
        help=f"Folder to crawl (default: {default_root}).",
    )
    parser.add_argument(
        "--out",
        default="species_forms.csv",
        help="Website CSV output path (default: species_forms.csv in current working directory).",
    )
    parser.add_argument(
        "--full-out",
        default="species_forms_full_dump.csv",
        help="Full dump CSV output path (default: species_forms_full_dump.csv in current working directory).",
    )
    parser.add_argument(
        "--index-out",
        default="",
        help="Move/ability index JSON output path (default: sibling move_ability_index.json next to --out).",
    )
    parser.add_argument(
        "--item-icon-out",
        default="static/images/items",
        help="Directory for extracted/rendered drop item icons (default: static/images/items).",
    )
    parser.add_argument(
        "--item-asset-cache",
        default="data/item_asset_cache.json",
        help="Incremental item asset cache path (default: data/item_asset_cache.json).",
    )
    parser.add_argument(
        "--refresh-item-assets",
        action="store_true",
        help="Ignore the item asset cache and rebuild archive indexes/drop icons.",
    )
    parser.add_argument(
        "--minecraft-client-jar",
        action="append",
        default=[],
        help="Optional Minecraft client JAR used for vanilla item models/textures. Can be passed multiple times.",
    )
    parser.add_argument(
        "--extra-lang-root",
        action="append",
        default=[],
        help="Optional extra language path (file or directory). Can be passed multiple times.",
    )
    parser.add_argument(
        "--no-bedrock-resolvers",
        action="store_true",
        help="Disable scraping of Bedrock resolver/species assets for additional model-form aliases.",
    )
    parser.add_argument(
        "--include-connector-cache",
        action="store_true",
        help="Include JARs/files under .connector directories. By default these Sinytra connector rebuild caches are skipped.",
    )
    args = parser.parse_args()

    global INCLUDE_CONNECTOR_CACHE
    INCLUDE_CONNECTOR_CACHE = bool(args.include_connector_cache)
    _clear_source_discovery_caches()

    search_root = Path(args.search_root).resolve()
    out_path = Path(args.out).resolve()
    full_out_path = Path(args.full_out).resolve()
    index_out_path = Path(args.index_out).resolve() if args.index_out else (out_path.parent / "move_ability_index.json")
    item_icon_out_path = Path(args.item_icon_out).resolve()
    item_asset_cache_path = Path(args.item_asset_cache).resolve()
    extra_lang_roots = [Path(path).resolve() for path in args.extra_lang_root]
    minecraft_client_jars = [Path(path).resolve() for path in args.minecraft_client_jar]
    if not search_root.exists():
        print(f"[ERROR] Search root does not exist: {search_root}")
        return 1

    started_at = time.perf_counter()
    stage_started_at = started_at
    translations = _collect_translations(search_root, extra_lang_roots)
    print(f"[TIMING] Translations and source inventory: {time.perf_counter() - stage_started_at:.2f}s")
    stage_started_at = time.perf_counter()
    rows = build_rows(search_root, translations, include_bedrock_resolvers=not args.no_bedrock_resolvers)
    appearance_models = enrich_interaction_appearance_models(rows, Path(__file__).parent / "static" / "models")
    print(f"[INFO] Prepared {appearance_models} interaction appearance models.")
    print(f"[TIMING] Species, forms, spawns, and drops: {time.perf_counter() - stage_started_at:.2f}s")
    stage_started_at = time.perf_counter()
    index_payload = _collect_move_ability_index(search_root, translations)
    sightings_index = _collect_sightings_index(search_root, minecraft_client_jars, translations)
    print(f"[TIMING] Move and ability index: {time.perf_counter() - stage_started_at:.2f}s")
    # Parsed source payloads are no longer needed once all generated data and
    # indexes are assembled. Release them before item model resolution.
    _SOURCE_TEXT_CACHE.clear()
    _PARSED_JSON_CACHE.clear()
    stage_started_at = time.perf_counter()
    rendered_icons, total_drop_items = enrich_drop_icons(
        rows,
        search_root,
        item_icon_out_path,
        minecraft_client_jars or None,
        cache_path=item_asset_cache_path,
        refresh_cache=bool(args.refresh_item_assets),
    )
    print(f"[TIMING] Drop item icons: {time.perf_counter() - stage_started_at:.2f}s")
    stage_started_at = time.perf_counter()
    write_website_csv(rows, out_path)
    write_full_dump_csv(rows, full_out_path)
    write_index_json(index_payload, index_out_path)
    write_index_json(sightings_index, out_path.parent / "sightings_index.json")
    print(f"[TIMING] Output files: {time.perf_counter() - stage_started_at:.2f}s")
    print(f"Wrote {len(rows)} rows to: {out_path}")
    print(f"Wrote {len(rows)} rows to: {full_out_path}")
    print(f"Wrote move/ability index to: {index_out_path}")
    print(f"Resolved {rendered_icons}/{total_drop_items} drop item icons in: {item_icon_out_path}")
    print(f"Updated incremental item asset cache: {item_asset_cache_path}")
    print(f"[TIMING] Total generation: {time.perf_counter() - started_at:.2f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
