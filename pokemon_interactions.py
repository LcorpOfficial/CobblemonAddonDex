"""Extract item cosmetics and item-driven interactions from pack data.

The small Molang reader below only interprets data-changing calls and the
conditions around them. It never executes pack code. Unsupported expressions
are reported instead of guessing a destination form.
"""

from __future__ import annotations

import copy
import json
import re
from functools import lru_cache

from item_components import merge_item_predicates
from resource_names import strip_resource_namespace


def add_interaction_appearance_rows(rows, resolver, interactions, visual_aspects, known_species_lookup):
    """Expose configured choice appearances reached by interactions/evolutions.

    Require all three sources: an assigned aspect feature, an interaction
    applying its value, and a matching visual variation. Asset labels alone
    still cannot manufacture form entries.
    """
    evolution_queries = {}
    interaction_queries = {}
    for row in rows.values():
        for evolution in json.loads(row.get("evolutions_json", "[]")):
            species = known_species_lookup.get(_key(evolution.get("target_species_id", "")))
            if species and evolution.get("method") == "Item Interact" and evolution.get("target_query"):
                evolution_queries.setdefault(species, set()).add(evolution["target_query"])
    for _source, payload in interactions:
        species_ids = set()
        for requirement in payload.get("requirements", []):
            if requirement.get("variant", "").split(":")[-1] == "properties":
                for token in str(requirement.get("target", "")).split():
                    species = known_species_lookup.get(_key(token))
                    if species:
                        species_ids.add(species)
        for species in species_ids:
            for interaction in payload.get("interactions", []):
                for effect in interaction.get("effects", []):
                    interaction_queries.setdefault(species, set()).update(re.findall(
                        r"(?:q|query)\.pokemon\.apply\(['\"]([^'\"]+)['\"]\)", str(effect.get("script", ""))))
    queries = {species: evolution_queries.get(species, set()) | interaction_queries.get(species, set())
               for species in evolution_queries.keys() | interaction_queries.keys()}
    for species, applied_queries in queries.items():
        original_forms = list(resolver.groups[species])
        for provider in resolver.providers[species]:
            if provider.get("type") not in {"choice", "weighted_choice"} or not provider.get("isAspect", True):
                continue
            choices = resolver._choices(provider)
            provider_aspects = set().union(*(resolver._aspect(provider, c) for c in choices))
            applied = {value for query in applied_queries for token in query.split() if "=" in token
                       for key, value in [token.split("=", 1)] if key in provider.get("keys", []) and value in choices}
            for choice in choices:
                # Optional choice features can default to "false" while using
                # "none" to remove an equipped appearance. That reset selects
                # the existing underlying form; it is not another appearance.
                # This only controls inferred rows: explicitly declared forms
                # with these names remain intact, as does Vivillon's "null".
                if choice in {"none", "false", "default", "normal", "base"}:
                    continue
                if choice not in applied or choice == str(provider.get("default", "")).lower():
                    continue
                aspects = resolver._aspect(provider, choice)
                if any(aspects and aspects.issubset(r["_form_aspects"]) for r in original_forms):
                    continue
                if not aspects or not any(aspects.issubset(v) for v in visual_aspects.get(species, [])):
                    continue
                property_tokens = {key + "=" + choice for key in provider.get("keys", [])}
                interactive = any(property_tokens.intersection(query.split())
                                  for query in interaction_queries.get(species, []))
                evolution_bases = {name for query in evolution_queries.get(species, [])
                                   if property_tokens.intersection(query.split())
                                   for name in resolver.resolve_spawn(species, {"pokemon": query}, "Base")}
                for base in original_forms:
                    if provider_aspects.intersection(base["_form_aspects"]):
                        continue
                    if not interactive and base["form_name"] not in evolution_bases:
                        continue
                    required = sorted(base["_form_aspects"] | aspects)
                    label = choice.replace("_", " ").replace("-", " ").title()
                    name = label if base["form_name"].lower() == "base" else base["form_name"] + " " + label
                    key = species, name.lower()
                    if key in rows:
                        continue
                    row = copy.deepcopy(base)
                    raw = {"name": name, "aspects": required}
                    row.update(form_name=name, _raw_form_payload=raw, _raw_form_payloads=[json.dumps(raw)],
                               _interaction_appearance=True,
                               form_aliases_json=json.dumps([name, *required,
                                   *(k + "=" + choice for k in provider.get("keys", []))]))
                    rows[key] = row


def _key(value):
    return re.sub(r"[^a-z0-9]", "", strip_resource_namespace(value).lower())


class UnsupportedMolang(ValueError):
    pass


class _Parser:
    pattern = re.compile(r"\s*(?:('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")|(\d+(?:\.\d+)?)|([a-zA-Z_][\w.]*)|(\|\||&&|==|!=|[!?:=+(),;{}]))")

    def __init__(self, text):
        self.tokens = []
        position = 0
        while position < len(text.rstrip()):
            match = self.pattern.match(text, position)
            if not match:
                raise UnsupportedMolang(text[position:position + 50])
            string, number, name, operator = match.groups()
            self.tokens.append(("literal", string[1:-1]) if string else
                               ("literal", float(number)) if number else
                               ("name", name.lower()) if name else (operator, operator))
            position = match.end()
        self.tokens.append(("end", ""))
        self.index = 0

    def peek(self):
        return self.tokens[self.index][0]

    def take(self, expected=None):
        token = self.tokens[self.index]
        if expected and token[0] != expected:
            raise UnsupportedMolang(f"Expected {expected}, found {token}")
        self.index += 1
        return token

    def sequence(self, end="end"):
        nodes = []
        while self.peek() != end:
            if self.peek() == ";":
                self.take()
                continue
            nodes.append(self.expression())
            if self.peek() == ";":
                self.take()
            elif self.peek() != end:
                raise UnsupportedMolang("Missing statement separator")
        return ("sequence", nodes)

    def expression(self, minimum=0):
        kind, value = self.take()
        if kind == "literal":
            node = ("literal", value)
        elif kind == "!":
            node = ("!", self.expression(6))
        elif kind == "(":
            node = self.expression()
            self.take(")")
        elif kind == "{":
            node = self.sequence("}")
            self.take("}")
        elif kind == "name":
            if value == "return":
                node = ("return", self.expression())
            elif self.peek() == "(":
                self.take()
                args = []
                while self.peek() != ")":
                    args.append(self.expression())
                    if self.peek() != ",":
                        break
                    self.take()
                self.take(")")
                node = ("call", value, args)
            else:
                node = ("name", value)
        else:
            raise UnsupportedMolang(f"Unexpected {kind}")
        precedence = {"=": 1, "?": 2, "||": 3, "&&": 4, "==": 5, "!=": 5, "+": 6}
        while precedence.get(self.peek(), 0) > minimum:
            operator = self.take()[0]
            if operator == "?":
                yes = self.expression()
                # Molang also permits a conditional with no else branch.
                if self.peek() == ":":
                    self.take()
                    no = self.expression(1)
                else:
                    no = ("literal", 0)
                node = ("?", node, yes, no)
            else:
                node = (operator, node, self.expression(precedence[operator] - (operator == "=")))
        return node


@lru_cache(maxsize=4096)
def _parse_script(text):
    parser = _Parser(text)
    return parser.sequence()


class _Return(Exception):
    pass


def _evaluate(node, state, variables, call):
    kind = node[0]
    evaluate = lambda n: _evaluate(n, state, variables, call)
    if kind == "literal":
        return node[1]
    if kind == "sequence":
        value = 0
        for child in node[1]:
            value = evaluate(child)
        return value
    if kind == "return":
        raise _Return()
    if kind == "name":
        name = node[1]
        if name in {"true", "false"}:
            return name == "true"
        if name in {"q.pokemon.in_battle", "query.pokemon.in_battle"}:
            state.notes.add("Outside battle")
            return False
        if name in {"q.pokemon.form", "query.pokemon.form"}:
            return state.raw_form_name()
        if name.startswith(("v.", "variable.")) and name in variables:
            return variables[name]
        raise UnsupportedMolang(name)
    if kind == "call":
        return call(node[1].replace("query.", "q.", 1), [evaluate(arg) for arg in node[2]])
    if kind == "!":
        return not evaluate(node[1])
    if kind == "?":
        return evaluate(node[2] if evaluate(node[1]) else node[3])
    if kind == "&&":
        return evaluate(node[1]) and evaluate(node[2])
    if kind == "||":
        return evaluate(node[1]) or evaluate(node[2])
    if kind == "=":
        if node[1][0] != "name" or not node[1][1].startswith(("v.", "variable.")):
            raise UnsupportedMolang("Unsupported assignment")
        variables[node[1][1]] = evaluate(node[2])
        return variables[node[1][1]]
    left, right = evaluate(node[1]), evaluate(node[2])
    if kind == "==":
        return left == right
    if kind == "!=":
        return left != right
    if kind == "+":
        return left + right
    raise UnsupportedMolang(kind)


class _State:
    def __init__(self, species, row, resolver, lookup):
        self.species, self.row, self.resolver, self.lookup = species, row, resolver, lookup
        self.aspects = set(row.get("_form_aspects", []))
        self.values = {}
        self.notes = set()
        self.changed = False
        for provider in resolver.providers.get(species, []):
            choices = ["true", "false"] if provider.get("type") == "flag" else resolver._choices(provider)
            choice = next((c for c in choices if resolver._aspect(provider, c) and
                           resolver._aspect(provider, c).issubset(self.aspects)), None)
            if choice is None:
                default = str(provider.get("default", "")).lower()
                options = list(dict.fromkeys([default, *choices]))
                # Add implicit defaults only while they still select this row.
                # Base can represent a non-default choice when the default
                # itself selects a named form.
                choice = next((c for c in options if c in choices and
                               resolver._match(species, frozenset(self.aspects | set(resolver._aspect(provider, c)))) is row), "")
            self.aspects.update(resolver._aspect(provider, choice))
            for key in provider.get("keys", []):
                self.values[key.lower()] = choice

    def target(self):
        return self.resolver._match(self.species, frozenset(self.aspects))

    def raw_form_name(self):
        target = self.target() or self.row
        return str(target.get("_raw_form_payload", {}).get("name") or target["form_name"]).lower()

    def matches(self, query):
        tokens = str(query).lower().split()
        for token in tokens:
            if "=" not in token:
                if _key(token) in self.lookup:
                    if self.lookup[_key(token)] != self.species:
                        return False
                    continue
                key, expected = token, "true"
            else:
                key, expected = token.split("=", 1)
            if key == "species":
                if self.lookup.get(_key(expected)) != self.species:
                    return False
            elif key == "form":
                target = self.target()
                if not target or target["form_name"] not in self.resolver.resolve(self.species, expected):
                    return False
            elif key in self.values:
                if self.values[key] != expected:
                    return False
            elif key in {"gender", "level", "friendship", "shiny"}:
                self.notes.add(f"{key.title()}: {expected.title()}")
            elif (token in self.aspects) or (key in self.aspects and expected == "true"):
                continue
            elif expected == "false":
                continue
            else:
                return False
        return True

    def apply(self, query):
        for token in str(query).lower().split():
            key, value = token.split("=", 1) if "=" in token else (token, "true")
            if key == "species" or _key(token) in self.lookup:
                species = self.lookup.get(_key(value if key == "species" else token))
                if not species:
                    raise UnsupportedMolang(f"Unknown species: {token}")
                if species != self.species:
                    default = next((r for r in self.resolver.groups[species] if r.get("form_is_default")),
                                   self.resolver.groups[species][0])
                    replacement = _State(species, default, self.resolver, self.lookup)
                    self.species, self.aspects, self.values = species, replacement.aspects, replacement.values
            elif key == "form":
                names = self.resolver.resolve(self.species, value)
                if not names:
                    raise UnsupportedMolang(f"Unknown form: {value}")
                self.aspects = set(next(r for r in self.resolver.groups[self.species] if r["form_name"] == names[0])["_form_aspects"])
            else:
                provider = next((p for p in self.resolver.providers.get(self.species, []) if key in p.get("keys", [])), None)
                if provider:
                    choices = ["true", "false"] if provider.get("type") == "flag" else self.resolver._choices(provider)
                    if value not in choices:
                        raise UnsupportedMolang(f"Invalid feature value: {token}")
                    for choice in choices:
                        self.aspects.difference_update(self.resolver._aspect(provider, choice))
                    self.aspects.update(self.resolver._aspect(provider, value))
                    for alias in provider.get("keys", []):
                        self.values[alias] = value
                elif value == "false":
                    self.aspects.discard(key)
                elif value == "true":
                    self.aspects.add(key)
                else:
                    raise UnsupportedMolang(f"Unknown feature: {token}")
            self.changed = True


def populate_item_features(rows, resolver, resources, translations, item_meta, form_aliases, known_species_lookup):
    """Populate generator rows using already-discovered, precedence-ordered resources."""
    lookup = {_key(name): species for name, species in known_species_lookup.items()}
    cosmetics = {}
    for _source, payload in resources("cosmetic_items"):
        for query in payload.get("pokemon", []):
            # The first token identifies a species; following tokens constrain its forms.
            species = lookup.get(_key(str(query).split()[0]))
            if not species:
                continue
            for row in resolver.groups[species]:
                state = _State(species, row, resolver, lookup)
                if not state.matches(query):
                    continue
                bucket = cosmetics.setdefault((species, row["form_name"]), [])
                for cosmetic in payload.get("cosmeticItems", []):
                    item = item_meta(cosmetic.get("consumedItem"))
                    if not item:
                        continue
                    aspects = cosmetic.get("aspects") or ["cosmetic_item-" + item["item_id"].split(":")[-1]]
                    labels = []
                    # Dex form labels may describe an appearance without a species form row.
                    for aspect in aspects:
                        canonical = form_aliases.get((species.lower(), re.sub(r"[_-]", " ", aspect).title().lower()))
                        if canonical:
                            label_key = f"cobblemon.ui.pokedex.info.form.{species}-{canonical.lower().replace(' ', '-')}"
                            labels.append(translations.get(label_key) or canonical)
                    if not labels:
                        for target in reversed(resolver.groups[species]):
                            required = target.get("_form_aspects", set())
                            if required and required.intersection(aspects) and required.issubset(state.aspects | set(aspects)):
                                raw = target.get("_raw_form_payload", {}).get("name", target["form_name"])
                                label_key = f"cobblemon.ui.pokedex.info.form.{species}-{str(raw).lower()}"
                                labels.append(translations.get(label_key) or raw)
                                break
                    item.update({"item_name": item["display_name"],
                                 "display_name": " / ".join(dict.fromkeys(labels)) or item["display_name"],
                                 "aspects": aspects})
                    if item not in bucket:
                        bucket.append(item)

    actions = {}
    for source, payload in resources("action_effects"):
        normalized = source.replace("\\", "/")
        match = re.search(r"/data/([^/]+)/action_effects/(.+)\.json$", "/" + normalized)
        if match:
            namespace, path = match.groups()
            # Cobblemon action effects are addressed by their filename, including misc/.
            actions.setdefault(namespace + ":" + path.split("/")[-1], payload)

    interaction_rows = {}
    unresolved = set()
    for source, payload in resources("pokemon_interactions"):
        top = payload.get("requirements", [])
        species_ids = set()
        def find_species(requirement):
            if requirement.get("variant", "").split(":")[-1] == "properties":
                for token in str(requirement.get("target", "")).split():
                    candidate = lookup.get(_key(token.split("=", 1)[-1] if token.startswith("species=") else token))
                    if candidate:
                        species_ids.add(candidate)
            for child in requirement.get("possibilities", []):
                find_species(child)
        for requirement in top:
            find_species(requirement)
        if not species_ids:
            continue
        for species in species_ids:
            for row in resolver.groups[species]:
                for interaction in payload.get("interactions", []):
                    state = _State(species, row, resolver, lookup)
                    inputs = []
                    requirements = [*top, *interaction.get("requirements", [])]
                    held = [r.get("itemCondition") for r in requirements
                            if r.get("variant", "").split(":")[-1] == "owner_held_item"]
                    if held:
                        predicate = merge_item_predicates(held)
                        item = item_meta(predicate) if predicate else None
                        if not item:
                            continue
                        inputs.append(item)
                    def accepts(requirement):
                        variant = requirement.get("variant", "").split(":")[-1]
                        if variant == "properties":
                            return state.matches(requirement.get("target", ""))
                        if variant == "any":
                            # Evaluate independently: failed alternatives must not add inputs/notes.
                            for child in requirement.get("possibilities", []):
                                previous_inputs, previous_notes = list(inputs), set(state.notes)
                                if accepts(child):
                                    return True
                                inputs[:] = previous_inputs
                                state.notes = previous_notes
                            return False
                        if variant == "owner_held_item":
                            if requirement in requirements:
                                return bool(inputs)
                            predicate = merge_item_predicates([*held, requirement.get("itemCondition")])
                            item = item_meta(predicate) if predicate else None
                            if item:
                                inputs[:] = [item]
                            return bool(item)
                        if variant == "has_move":
                            move = requirement.get("move", {})
                            move = move.get("name", "") if isinstance(move, dict) else str(move)
                            move_name = translations.get("cobblemon.move." + move, move.replace("_", " ").title())
                            state.notes.add("Knows " + move_name)
                        elif variant == "time_range":
                            state.notes.add("Time: " + str(requirement.get("timeRanges", "")).replace("_", " ").title())
                        elif variant == "moon_phase":
                            state.notes.add("Moon: " + str(requirement.get("moonPhase", "")).replace("_", " ").title())
                        else:
                            state.notes.add(str(requirement.get("variant", "Requirement")).replace("_", " ").title())
                        return True
                    if not all(accepts(r) for r in requirements) or not inputs:
                        continue
                    scripts = [str(e.get("script", "")) for e in interaction.get("effects", []) if e.get("variant", "").split(":")[-1] == "script"]
                    uses_cosmetic = any("run_action_effect" in script for script in scripts)
                    contexts = cosmetics.get((species, row["form_name"]), []) if uses_cosmetic else []
                    # Include an empty slot: toggles/chisels do not require a cosmetic.
                    contexts = [None, *contexts] if uses_cosmetic else [None]
                    for cosmetic in contexts:
                        current = copy.copy(state)
                        current.aspects, current.values, current.notes = set(state.aspects), dict(state.values), set(state.notes)
                        if cosmetic:
                            current.aspects.update(cosmetic["aspects"])
                        outputs, variables = [], {}
                        def run_script(script, depth=0):
                            if depth > 8:
                                raise UnsupportedMolang("Recursive action effect")
                            def call(name, args):
                                if name == "q.pokemon.matches":
                                    return current.matches(args[0])
                                if name == "q.pokemon.apply":
                                    current.apply(args[0])
                                elif name == "q.pokemon.cosmetic_item.is_of":
                                    return bool(cosmetic and cosmetic["item_id"] == args[0])
                                elif name == "q.pokemon.has_effect":
                                    current.notes.add("Requires " + str(args[0]).split(":")[-1].replace("_", " ").title())
                                    return True
                                elif name == "q.pokemon.run_action_effect":
                                    action = actions.get(args[0])
                                    if action is None:
                                        raise UnsupportedMolang(f"Missing action effect: {args[0]}")
                                    for step in action.get("timeline", []):
                                        if step.get("type") == "molang":
                                            expressions = step.get("expressions", "")
                                            for expression in [expressions] if isinstance(expressions, str) else expressions:
                                                # Particle-only expressions cannot change an outcome.
                                                if any(t in expression for t in [".apply(", "v.", "variable.", "give_item(", "drop_item("]):
                                                    run_script(expression, depth + 1)
                                elif name in {"q.player.give_item", "q.pokemon.drop_item"}:
                                    item = item_meta(args[0])
                                    if item:
                                        item.update(kind="item", quantity=str(int(args[1])) if len(args) > 1 else "1",
                                                    action="Receive" if name == "q.player.give_item" else "Drops")
                                        outputs.append(item)
                                elif name not in {"q.pokemon.validate_moveset", "q.pokemon.spawn_bedrock_particles",
                                                  "q.player.play_sound_on_server", "q.player.main_held_item.shrink",
                                                  "q.player.main_held_item.damage",
                                                  "q.pokemon.remove_cosmetic_item"}:
                                    raise UnsupportedMolang(name)
                                return 0
                            try:
                                _evaluate(_parse_script(script), current, variables, call)
                            except _Return:
                                pass
                        try:
                            for effect in interaction.get("effects", []):
                                variant = effect.get("variant", "").split(":")[-1]
                                if variant in {"drop_item", "give_item"}:
                                    item = item_meta(effect.get("item"))
                                    if item:
                                        item.update(kind="item", quantity=str(effect.get("amount", "1")),
                                                    action="Drops" if variant == "drop_item" else "Receive")
                                        outputs.append(item)
                                elif variant == "script":
                                    run_script(effect.get("script", ""))
                            if current.changed:
                                target = current.target()
                                if not target:
                                    raise UnsupportedMolang("No entry for resulting aspects")
                                if (current.species, target["form_name"]) != (species, row["form_name"]):
                                    outputs.insert(0, {"kind": "pokemon", "species_id": current.species,
                                                       "form_name": target["form_name"], "action": "Changes to"})
                            if not outputs:
                                continue
                        except UnsupportedMolang as exc:
                            unresolved.add((source, str(exc)))
                            continue
                        result = {"inputs": inputs, "outputs": outputs, "conditions": sorted(current.notes),
                                  "cooldown_ticks": str(interaction.get("cooldown", "0"))}
                        if cosmetic:
                            result["cosmetic"] = cosmetic
                        bucket = interaction_rows.setdefault((species, row["form_name"]), [])
                        if result not in bucket:
                            bucket.append(result)
    for row in rows.values():
        key = row["species_id"], row["form_name"]
        row["item_cosmetics_json"] = json.dumps(cosmetics.get(key, []), ensure_ascii=False)
        row["interactions_json"] = json.dumps(interaction_rows.get(key, []), ensure_ascii=False)
    for source, reason in sorted(unresolved):
        print(f"[WARN] Interaction outcome not inferred: {source}: {reason}")
