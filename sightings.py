"""Sighting requirement search, shared by browse controls and entry links."""

import functools
import json
import re
from collections import Counter
from pathlib import Path
from contextvars import ContextVar


INDEX_PATH = Path(__file__).parent / "data" / "sightings_index.json"
INDEX_CONTEXT = ContextVar("sightings_index", default=None)
FIELDS = (
    ("bucket", "Rarity Bucket"), ("dimension", "Dimension"), ("biome", "Biome"),
    ("context", "Context"), ("preset", "Preset"), ("structure", "Structures"),
    ("weather", "Weather"), ("habitat", "Habitat"), ("time", "Time"),
    ("moon_phase", "Moon Phase"), ("slime_chunk", "Slime Chunk"),
    ("open_sky", "Open Sky"), ("block", "Preferred Blocks"),
)
RANGES = (("light", "Light Level", 0, 15), ("sky_light", "Sky Light Level", 0, 15),
          ("y", "Min/Max Y", -64, 320))
MOON_PHASES = ("Full moon", "Waning gibbous", "Last quarter", "Waning crescent",
               "New moon", "Waxing crescent", "First quarter", "Waxing gibbous")
CONTEXTS = {"grounded": "On land", "fishing": "Fishing", "surface": "Water surface",
            "submerged": "Underwater", "seafloor": "Seafloor", "blood-moon": "Blood Moon"}
WEATHER = {"rain": "Rain", "clear": "Clear weather", "thunder": "Thunderstorm",
           "no_thunder": "No thunder"}
BOOLEAN_FIELDS = {"open_sky", "slime_chunk"}
# Dimension-wide constraints are not useful evidence for a specific biome.
IGNORED_BIOME_SEARCH_TAGS = frozenset({
    "#cobblemon:is_overworld", "#minecraft:is_overworld", "#minecraft:is_nether",
    "#cobblemon:is_end", "#aether:is_aether", "#cobblemon:is_otherside",
})


def load_index():
    contextual = INDEX_CONTEXT.get()
    if contextual is not None:
        return contextual
    try:
        stat = INDEX_PATH.stat()
        return _read_index(str(INDEX_PATH), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}


@functools.lru_cache(maxsize=1)
def _read_index(path, mtime, size):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def values(raw):
    if raw is None or raw == "":
        return []
    return raw if isinstance(raw, list) else [raw]


def mapping(raw):
    if isinstance(raw, dict):
        return dict(raw)
    try:
        data = json.loads(raw or "{}")
        return dict(data) if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def tokens(raw):
    return [part.strip().lower() for value in values(raw)
            for part in re.split(r"[;,]", str(value)) if part.strip()]


def phase_values(raw):
    result = set()
    for token in tokens(raw):
        match = re.fullmatch(r"(\d+)-(\d+)", token)
        if match:
            low, high = sorted(map(int, match.groups()))
            result.update(str(i) for i in range(max(0, low), min(7, high) + 1))
        elif token in {str(i) for i in range(8)}:
            result.add(token)
    return result


def expand_biomes(raw, index=None, *, for_search=False):
    index = index if index is not None else load_index()
    tags = index.get("biome_search_tags", index.get("biome_tags", {})) if for_search else index.get("biome_tags", {})
    result = set()
    for value in values(raw):
        token = str(value).strip().lower()
        if for_search and token in IGNORED_BIOME_SEARCH_TAGS:
            continue
        if token:
            result.update(tags.get(token, [token]) if token.startswith("#") else [token])
    return result


def _biome_tag_descendants(roots, index):
    children = index.get("biome_tag_children", {})
    descendants = set()
    pending = list(roots)
    while pending:
        tag = pending.pop()
        if tag in descendants or tag in IGNORED_BIOME_SEARCH_TAGS:
            continue
        descendants.add(tag)
        pending.extend(children.get(tag, []))
    return descendants


def clock_time(ticks):
    minutes = ((int(ticks) % 24000) * 60 // 1000 + 6 * 60) % (24 * 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def label(field, value, index=None):
    if field == "moon_phase" and value in {str(i) for i in range(8)}:
        return MOON_PHASES[int(value)]
    if field in {"open_sky", "slime_chunk"}:
        return {"true": "Yes", "false": "No"}.get(value, value)
    if field == "context":
        return CONTEXTS.get(value, value.replace("_", " ").title())
    if field == "weather":
        return WEATHER.get(value, value)
    if field == "time" and re.fullmatch(r"\d+-\d+", value):
        low, high = value.split("-", 1)
        return f"{clock_time(low)}–{clock_time(high)}"
    token = value.lstrip("#")
    namespace, path = token.split(":", 1) if ":" in token else ("minecraft", token)
    name = path.replace("_", " ").replace("-", " ").replace("/", " ").title()
    if field in {"biome", "structure", "block", "dimension"}:
        index = load_index() if index is None else index
        translated = index.get("resource_names", {})
        resource = path.replace("/", ".")
        registry = {"biome": "worldgen.biome", "structure": "worldgen.structure"}.get(field, field)
        prefix = f"tag.{registry}" if value.startswith("#") else field
        name = translated.get(f"{prefix}.{namespace}.{resource}", name)
        if field == "block" and not value.startswith("#"):
            name = translated.get(f"block.{namespace}.{resource}", translated.get(f"item.{namespace}.{resource}", name))
        if field == "dimension":
            name = {"minecraft:overworld": "Overworld", "minecraft:the_nether": "The Nether",
                    "minecraft:the_end": "The End"}.get(value, name)
        if value.startswith("#"):
            name += " (tag)"
    return name


def _bool_token(value):
    return "true" if str(value).lower() in {"true", "1", "yes"} else "false"


def _condition_pair(raw, excluded_raw=None):
    condition = mapping(raw)
    nested = mapping(condition.pop("condition", {}))
    excluded = mapping(condition.pop("anticondition", {}))
    condition.update(nested)
    excluded.update(mapping(excluded_raw))
    return condition, excluded


def _spawn_requirements(spawn, index):
    """Apply inherited presets before the referring preset/spawn's own values."""
    presets = index.get("presets", {})
    own, own_excluded = _condition_pair(spawn.get("condition_json"), spawn.get("anticondition_json"))
    names = set()

    def resolve(reference, namespace="cobblemon", visiting=frozenset()):
        candidates = ([reference, f"cobblemon:{reference}"] if namespace == "cobblemon" else
                      [f"{namespace}:{reference}", reference, f"cobblemon:{reference}"])
        if ":" in reference:
            candidates = [reference]
        name = next((candidate for candidate in candidates if candidate in presets), reference)
        names.add(name)
        canonical = name if ":" in name else f"cobblemon:{name}"
        if canonical in visiting:
            return {}, {}
        payload = mapping(presets.get(name))
        condition, excluded = _condition_pair(payload.get("condition"), payload.get("anticondition"))
        inherited, inherited_excluded = {}, {}
        for child in tokens(payload.get("presets")) + tokens(condition.pop("presets", None)):
            child_condition, child_excluded = resolve(child, canonical.split(":", 1)[0], visiting | {canonical})
            inherited.update(child_condition)
            inherited_excluded.update(child_excluded)
        inherited.update(condition)
        inherited_excluded.update(excluded)
        return inherited, inherited_excluded

    condition, excluded = {}, {}
    direct_names = tokens(spawn.get("presets")) + tokens(own.pop("presets", None))
    names.update(direct_names)
    for preset in direct_names:
        inherited, inherited_excluded = resolve(preset)
        condition.update(inherited)
        excluded.update(inherited_excluded)
    condition.update(own)
    excluded.update(own_excluded)
    return condition, excluded, names


def prepare_spawn(spawn, index=None):
    """Index the effective requirements once, when CSV entries are normalized."""
    index = load_index() if index is None else index
    condition, excluded, preset_names = _spawn_requirements(spawn, index)
    bucket = str(spawn.get("bucket") or "").lower()
    fields = {key: set() for key, _ in FIELDS}
    fields["bucket"] = {"ultra-rare" if bucket == "ulra-rare" else bucket} - {""}
    fields["context"] = {str(spawn.get("context") or "").lower()} - {""}
    if spawn.get("spawn_kind") == "blood-moon" or condition.get("bloodMoonOnly") is True:
        fields["context"].add("blood-moon")
    fields["preset"] = preset_names
    fields["habitat"] = {str(spawn.get("habitat_id") or "").lower()} - {""}
    for field, keys in (("dimension", ("dimensions",)), ("biome", ("biomes", "biome")),
                        ("structure", ("structures",)),
                        ("block", ("neededBaseBlocks", "neededNearbyBlocks"))):
        fields[field] = {str(v).strip().lower() for key in keys for v in values(condition.get(key))}
    biome_requirements = list(fields["biome"])
    excluded_biomes = expand_biomes(values(excluded.get("biomes")) + values(excluded.get("biome")), index)
    location_biomes = expand_biomes(biome_requirements, index) - excluded_biomes
    fields["biome"] = expand_biomes(biome_requirements, index, for_search=True) - excluded_biomes
    dimensions = index.get("dimension_biomes", {})
    if not fields["dimension"]:
        # Missing dimension requirements are not evidence of a location. Infer
        # membership only from allowed biomes, after expanding tags/exclusions.
        fields["dimension"] = {dimension for dimension, biomes in dimensions.items()
                               if location_biomes.intersection(biomes)}
    fields["dimension"] -= {str(value).lower() for value in values(excluded.get("dimensions"))}
    fields["time"] = set(tokens(condition.get("timeRange")))
    fields["moon_phase"] = phase_values(condition.get("moonPhase"))
    for field, key in (("slime_chunk", "isSlimeChunk"), ("open_sky", "canSeeSky")):
        if key in condition:
            fields[field].add(_bool_token(condition[key]))
    for key, yes, no in (("isRaining", "rain", "clear"), ("isThundering", "thunder", "no_thunder")):
        if key in condition:
            fields["weather"].add(yes if _bool_token(condition[key]) == "true" else no)
    spawn["sighting_search"] = {"fields": fields, "condition": condition, "excluded": excluded,
                                "biome_requirements": biome_requirements}
    return spawn["sighting_search"]


def parse_filters(args):
    filters = {key: set(str(v).strip().lower() for v in args.getlist(f"sighting_{key}") if str(v).strip())
               for key, _ in FIELDS}
    index = load_index()
    roots = {value for value in filters["biome"] if value.startswith("#")}
    roots.update(str(value).strip().lower() for value in args.getlist("sighting_biome_tag")
                 if str(value).strip().startswith("#"))
    filters["biome"] = expand_biomes(list(filters["biome"]), index) or filters["biome"]
    # Hidden tag roots keep the original tag search when the form submits its
    # selected member biomes. Clearing all members also clears the tag search.
    filters["biome_tags"] = roots if filters["biome"] else set()
    filters["biome_tag_members"] = expand_biomes(list(filters["biome_tags"]), index)
    filters["biome_allowed_tags"] = _biome_tag_descendants(filters["biome_tags"], index)
    for key, _, floor, ceiling in RANGES:
        def bound(suffix, default):
            try:
                return max(floor, min(ceiling, int(args.get(f"sighting_{key}_{suffix}", default))))
            except (ValueError, TypeError):
                return default
        low, high = sorted((bound("min", floor), bound("max", ceiling)))
        filters[key] = {"min": low, "max": high, "floor": floor, "ceiling": ceiling,
                        "active": low > floor or high < ceiling}
    return filters


def active(filters):
    return any(filters.get(key) for key, _ in FIELDS) or any(
        filters.get(key, {}).get("active") for key, *_ in RANGES)


def url_args(filters):
    args = {f"sighting_{key}": sorted(filters[key]) for key, _ in FIELDS if filters.get(key)}
    if filters.get("biome_tags"):
        args["sighting_biome_tag"] = sorted(filters["biome_tags"])
    for key, *_ in RANGES:
        bounds = filters.get(key, {})
        if bounds.get("active"):
            args.update({f"sighting_{key}_min": bounds["min"], f"sighting_{key}_max": bounds["max"]})
    return args


def _range(condition, key):
    names = {"y": ("minY", "maxY"), "light": ("minLight", "maxLight"),
             "sky_light": ("minSkyLight", "maxSkyLight")}
    low_key, high_key = names[key]
    low, high = condition.get(low_key), condition.get(high_key)
    if key == "y" and "y" in condition:
        match = re.fullmatch(r"(-?\d+)\s*-\s*(-?\d+)", str(condition["y"]))
        if match:
            low, high = map(int, match.groups())
    try:
        return (float(low) if low is not None else float("-inf"),
                float(high) if high is not None else float("inf"))
    except (ValueError, TypeError):
        return float("-inf"), float("inf")


def matches_spawn(spawn, filters):
    data = spawn.get("sighting_search") or prepare_spawn(spawn)
    for key, _ in FIELDS:
        selected = filters.get(key, set())
        if selected and not selected.intersection(data["fields"][key]):
            return False
    if filters.get("biome_tags"):
        selected = filters["biome"]
        direct_biomes = selected - filters["biome_tag_members"]
        found = bool(direct_biomes.intersection(data["fields"]["biome"]))
        index = load_index()
        for requirement in data["biome_requirements"]:
            if not requirement.startswith("#"):
                found |= requirement in selected and requirement in data["fields"]["biome"]
            elif requirement in filters["biome_allowed_tags"]:
                found |= bool(expand_biomes(requirement, index, for_search=True)
                              .intersection(selected, data["fields"]["biome"]))
            if found:
                break
        if not found:
            return False
    if filters.get("dimension") and filters.get("biome"):
        dimension_biomes = load_index().get("dimension_biomes", {})
        selected_dimensions = filters["dimension"].intersection(data["fields"]["dimension"])
        candidates = filters["biome"].intersection(data["fields"]["biome"])
        if all(dimension in dimension_biomes for dimension in selected_dimensions) and not any(
            candidates.intersection(dimension_biomes[dimension]) for dimension in selected_dimensions
        ):
            return False
    for key, *_ in RANGES:
        bounds = filters.get(key, {})
        if not bounds.get("active"):
            continue
        low, high = _range(data["condition"], key)
        low, high = max(low, bounds["min"]), min(high, bounds["max"])
        if low > high:
            return False
        excluded = data["excluded"]
        low_key, high_key = {"y": ("minY", "maxY"), "light": ("minLight", "maxLight"),
                             "sky_light": ("minSkyLight", "maxSkyLight")}[key]
        if low_key in excluded or high_key in excluded:
            excluded_low, excluded_high = _range(excluded, key)
            if excluded_low <= low and high <= excluded_high:
                return False
    return True


def collect_options(entries):
    """Collect selection-wide choices once without visitor-specific state."""
    index = load_index()
    options = {key: set() for key, _ in FIELDS}
    for key in BOOLEAN_FIELDS:
        options[key].update({"true", "false"})
    options["dimension"].update(index.get("dimension_biomes", {}))
    habitat_labels = {}
    for entry in entries:
        for spawn in entry.get("spawn_entries", []):
            data = spawn.get("sighting_search") or prepare_spawn(spawn)
            for key, _ in FIELDS:
                options[key].update(data["fields"][key])
            if spawn.get("habitat_id") and spawn.get("habitat_name"):
                habitat_labels[spawn["habitat_id"].lower()] = spawn["habitat_name"]
    return {key: frozenset(values) for key, values in options.items()}, habitat_labels


def build_options(entries, filters, *, choices=None):
    index = load_index()
    base_options, habitat_labels = choices if choices is not None else collect_options(entries)
    options = {key: set(base_options[key]) | set(filters.get(key, set())) for key, _ in FIELDS}
    result = []
    for key, title in FIELDS:
        labels = {value: habitat_labels.get(value, label(key, value, index)) if key == "habitat" else label(key, value, index)
                  for value in options[key] if value}
        counts = Counter(text.casefold() for text in labels.values())
        for value, text in labels.items():
            if key in {"biome", "structure", "block", "dimension"} and counts[text.casefold()] > 1:
                namespace = value.lstrip("#").split(":", 1)[0] if ":" in value else "minecraft"
                mod_name = index.get("mod_names", {}).get(namespace, namespace.replace("_", " ").title())
                labels[value] = f"{text} ({mod_name})"
        selected = filters.get(key, set())
        result.append({"key": key, "label": title, "param": f"sighting_{key}",
                       "boolean": key in BOOLEAN_FIELDS,
                       "options": [{"value": value, "label": text, "selected": value in selected}
                                   for value, text in sorted(labels.items(), key=lambda pair: pair[1].casefold())]})
    return result


def condition_args(key, value=None, condition=None):
    """Use original identifiers, including tags, when a sighting chip is clicked."""
    direct = {"biomes": "biome", "biome": "biome", "dimensions": "dimension",
              "structures": "structure", "neededBaseBlocks": "block", "neededNearbyBlocks": "block",
              "timeRange": "time", "presets": "preset"}
    if key in direct:
        return {f"sighting_{direct[key]}": tokens(value)}
    if key == "moonPhase":
        return {"sighting_moon_phase": sorted(phase_values(value))}
    if key in {"canSeeSky", "isSlimeChunk"}:
        return {"sighting_open_sky" if key == "canSeeSky" else "sighting_slime_chunk": _bool_token(value)}
    if key in {"isRaining", "isThundering"}:
        choices = ("rain", "clear") if key == "isRaining" else ("thunder", "no_thunder")
        return {"sighting_weather": choices[0 if _bool_token(value) == "true" else 1]}
    if key == "bloodMoonOnly":
        return {"sighting_context": "blood-moon"}
    for field, low_key, high_key, floor, ceiling in (
        ("y", "minY", "maxY", -64, 320), ("light", "minLight", "maxLight", 0, 15),
        ("sky_light", "minSkyLight", "maxSkyLight", 0, 15),
    ):
        if key in {low_key, high_key, "y" if field == "y" else low_key}:
            low, high = _range(condition or {}, field)
            return {f"sighting_{field}_min": int(max(floor, low)), f"sighting_{field}_max": int(min(ceiling, high))}
    return {}
