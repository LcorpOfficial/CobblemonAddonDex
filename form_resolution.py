"""Resolve data-defined Cobblemon forms from assigned species features.

Species.getForm uses the last form whose aspects are all present. Feature
choices are alternatives, not extra forms; a mandatory choice can make the
synthetic standard form unreachable. Unknown/code-defined providers are left
alone rather than used as evidence to remove entries.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Tuple

from resource_names import strip_resource_namespace


def _token(value: Any) -> str:
    return str(value or "").strip().lower()


def _form_key(value: Any) -> str:
    # Keep punctuation: Unown ! and ? are distinct forms.
    return _token(value).replace("_", " ").replace("-", " ")


def _species_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", strip_resource_namespace(value).lower())


def collapse_identity_forms(rows: Dict[Tuple[str, str], Dict[str, Any]]) -> None:
    """Fold forms that only restate the species' intrinsic aspects into Base.

    Regional descendants can carry their ancestor's aspect on the species
    itself. A named form repeating that aspect and the same data is an alias
    for the species, not another appearance. Inspect every merged definition
    so an override from a species addition cannot be discarded.
    """
    for (species, form), row in list(rows.items()):
        base = rows.get((species, "base"))
        if form == "base" or base is None:
            continue
        species_payloads = [json.loads(raw) for raw in base.get("_raw_species_payloads", [])]
        intrinsic = {_token(a) for payload in species_payloads for a in payload.get("aspects", [])}
        form_payloads = [json.loads(raw) for raw in row.get("_raw_form_payloads", []) if raw]
        if not intrinsic or not form_payloads:
            continue
        redundant = True
        for payload in form_payloads:
            aspects = {_token(a) for a in payload.get("aspects", [])}
            if not aspects or not aspects.issubset(intrinsic):
                redundant = False
                break
            for key, value in payload.items():
                if key in {"name", "id", "aspects"}:
                    continue
                inherited = [p[key] for p in species_payloads if key in p]
                if not inherited and key == "battleOnly" and value is False:
                    continue
                if not inherited or any(value != existing for existing in inherited):
                    redundant = False
                    break
        if not redundant:
            continue
        aliases = [*json.loads(base.get("form_aliases_json", "[]")), row["form_name"],
                   *json.loads(row.get("form_aliases_json", "[]"))]
        base["form_aliases_json"] = json.dumps(list(dict.fromkeys(aliases)), ensure_ascii=False)
        for raw in row.get("_raw_form_payloads", []):
            if raw not in base.setdefault("_raw_form_payloads", []):
                base["_raw_form_payloads"].append(raw)
        rows.pop((species, form))


class SpeciesFormResolver:
    def __init__(self, rows: Dict[Tuple[str, str], Dict[str, Any]],
                 providers: Dict[str, Dict[str, Any]],
                 assignments: Dict[str, List[str]]):
        self.groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        self.providers: Dict[str, List[Dict[str, Any]]] = {}
        for (species, _form), row in rows.items():
            self.groups[species].append(row)
        for species, forms in self.groups.items():
            features = list(assignments.get(_species_key(species), []))
            for row in forms:
                for raw in row.get("_raw_species_payloads", []):
                    for feature in json.loads(raw).get("features", []):
                        if feature not in features:
                            features.append(feature)
                payload = row.get("_raw_form_payload", {})
                row["_form_aspects"] = frozenset(_token(a) for a in payload.get("aspects", []))
            self.providers[species] = [providers[f.split(":")[-1]] for f in features
                                       if f.split(":")[-1] in providers]

    @staticmethod
    def _choices(provider: Dict[str, Any]) -> List[str]:
        raw = provider.get("choices", [])
        return [_token(v) for v in (raw.keys() if isinstance(raw, dict) else raw)]

    @staticmethod
    def _aspect(provider: Dict[str, Any], choice: str) -> frozenset[str]:
        if not provider.get("isAspect", True):
            return frozenset()
        if provider.get("type") == "flag":
            keys = provider.get("keys", [])
            return frozenset([_token(keys[0])]) if choice == "true" and keys else frozenset()
        return frozenset([_token(provider.get("aspectFormat", "{{choice}}"))
                          .replace("{{choice}}", choice)]) if choice else frozenset()

    def _options(self, provider: Dict[str, Any], all_values: bool = False,
                 properties: Dict[str, str] | None = None) -> List[frozenset[str]]:
        keys = [_token(k) for k in provider.get("keys", [])]
        explicit = next((properties[k] for k in keys if properties and k in properties), None)
        default = _token(provider.get("default"))
        if provider.get("type") == "flag":
            values = ["false"] if all_values else (["false", "true"] if default == "random" else [default])
            if explicit in {"true", "false"}:
                values = [explicit]
        elif provider.get("type") in {"choice", "weighted_choice"}:
            choices = self._choices(provider)
            if explicit in choices:
                values = [explicit]
            elif all_values:
                values = choices + ([""] if default not in choices and default != "random" else [])
            else:
                values = choices if default == "random" else [default if default in choices else ""]
        else:
            return [frozenset()]
        return list(dict.fromkeys(self._aspect(provider, v) for v in values)) or [frozenset()]

    def _match(self, species: str, aspects: frozenset[str]) -> Dict[str, Any] | None:
        forms = self.groups.get(species, [])
        return next((r for r in reversed(forms) if r["form_name"].lower() != "base"
                     and r["_form_aspects"].issubset(aspects)),
                    next((r for r in forms if r["form_name"].lower() == "base"), None))

    def _states(self, species: str, properties: Dict[str, str] | None = None,
                aspects: Iterable[str] = ()) -> set[frozenset[str]]:
        relevant = frozenset().union(*(r["_form_aspects"] for r in self.groups[species]))
        states = {frozenset(aspects) & relevant}
        for provider in self.providers[species]:
            options = self._options(provider, properties=properties)
            states = {state | (option & relevant) for state in states for option in options}
        return states

    def prepare_rows(self, rows: Dict[Tuple[str, str], Dict[str, Any]]) -> None:
        for species, forms in self.groups.items():
            # To reach Base, all named forms must fail. Once a partial assignment
            # matches a form, adding aspects cannot make Base reachable again.
            states = {frozenset()}
            relevant = frozenset().union(*(r["_form_aspects"] for r in forms))
            for provider in self.providers[species]:
                states = {state | option for state in states
                          for option in {o & relevant for o in self._options(provider, all_values=True)}
                          if not any(r["form_name"].lower() != "base"
                                     and r["_form_aspects"].issubset(state | option) for r in forms)}
                if not states:
                    break
            base_reachable = any(not any(r["form_name"].lower() != "base"
                                         and r["_form_aspects"].issubset(state) for r in forms)
                                 for state in states)
            defaults = {r["form_name"] for state in self._states(species)
                        if (r := self._match(species, state)) is not None}
            default = next((r for r in forms if r["form_name"] in defaults), forms[0])
            for order, row in enumerate(forms):
                row["form_order"] = order
                row["form_is_default"] = row is default
            if not base_reachable:
                rows.pop((species, "base"), None)
                self.groups[species] = [r for r in forms if r["form_name"].lower() != "base"]

    def resolve(self, species: str, form: str = "Base") -> List[str]:
        forms = self.groups.get(species, [])
        if not forms:
            return []
        if _form_key(form) not in {"", "base", "normal", "default"}:
            regional = {"galarian": "galar", "alolan": "alola", "hisuian": "hisui", "paldean": "paldea"}
            raw_key = _form_key(form)
            # Prefer actual form names to aspect aliases shared by several
            # forms (for example galarian on Galar and Galar-Zen).
            exact = next((r for r in forms if _form_key(r["form_name"]) == raw_key), None)
            if exact:
                return [exact["form_name"]]
            key = " ".join(regional.get(t, t) for t in raw_key.split())
            for row in forms:
                aliases = [row["form_name"], *json.loads(row.get("form_aliases_json", "[]"))]
                if key in {" ".join(regional.get(t, t) for t in _form_key(a).split()) for a in aliases}:
                    return [row["form_name"]]
            return []
        defaults = [r["form_name"] for r in forms if r.get("form_is_default")]
        return defaults or [forms[0]["form_name"]]

    def resolve_spawn(self, species: str, spawn: Dict[str, Any], fallback: str) -> List[str]:
        if species not in self.groups:
            return []
        properties: Dict[str, str] = {}
        aspects: set[str] = set()
        tokens = _token(spawn.get("pokemon")).split()[1:]
        for token in tokens:
            if "=" in token:
                key, value = token.split("=", 1)
                properties[key] = value.strip('"')
            else:
                properties[token] = "true"
                aspects.add(token)
        explicit_form = spawn.get("form") or spawn.get("variant") or properties.get("form")
        if explicit_form:
            return self.resolve(species, str(explicit_form))
        for key in ("aspects",):
            value = spawn.get(key, [])
            aspects.update([value] if isinstance(value, str) else value)
        matches = {r["form_name"] for state in self._states(species, properties, aspects)
                   if (r := self._match(species, state)) is not None}
        # Retain references to real named forms used by packs with providers
        # supplied in mod code, but never create a row from a spawn label.
        if matches == {"Base"} and _form_key(fallback) != "base":
            resolved = self.resolve(species, fallback)
            if resolved:
                return resolved
        return [r["form_name"] for r in self.groups[species] if r["form_name"] in matches]
