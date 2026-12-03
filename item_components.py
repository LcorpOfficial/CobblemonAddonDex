"""Preserve item predicates and resolve component-bearing recipe results."""

from __future__ import annotations

import copy
import json


def component_subset(required, actual):
    if isinstance(required, dict):
        return isinstance(actual, dict) and all(
            key in actual and component_subset(value, actual[key]) for key, value in required.items())
    return required == actual


def item_predicate(value):
    if isinstance(value, dict):
        items = value.get("items") or value.get("item") or value.get("id") or ""
        if isinstance(items, list):
            items = items[0] if len(items) == 1 else ""
        return str(items), copy.deepcopy(value.get("components") or {})
    return str(value or ""), {}


def merge_item_predicates(values):
    """AND-ed owner-held-item requirements constrain one stack, not two inputs."""
    item_id, components = "", {}
    def merge(destination, incoming):
        for key, value in incoming.items():
            if key in destination and isinstance(value, dict) and isinstance(destination[key], dict):
                if not merge(destination[key], value):
                    return False
            elif key in destination and destination[key] != value:
                return False
            else:
                destination[key] = copy.deepcopy(value)
        return True
    for value in values:
        incoming_id, incoming_components = item_predicate(value)
        if incoming_id:
            if item_id and incoming_id != item_id:
                return None
            item_id = incoming_id
        if not merge(components, incoming_components):
            return None
    return {"items": item_id, "components": components} if item_id else None


class ItemComponentCatalog:
    def __init__(self, recipes, translations):
        self.translations = translations
        self.results = []
        for _source, recipe in recipes:
            result = recipe.get("result")
            if isinstance(result, dict) and result.get("components"):
                item_id, components = item_predicate(result)
                if item_id:
                    self.results.append((item_id, components))

    def resolve(self, value):
        item_id, required = item_predicate(value)
        candidates = [components for candidate_id, components in self.results
                      if candidate_id == item_id and required and component_subset(required, components)]
        # Only infer presentation when every matching recipe agrees.
        presentations = {json.dumps({key: c[key] for key in (
            "minecraft:custom_model_data", "minecraft:item_model", "minecraft:item_name", "minecraft:custom_name")
            if key in c}, sort_keys=True) for c in candidates}
        components = copy.deepcopy(candidates[0] if len(presentations) == 1 else required)
        components.update(required)
        result = {"item_id": item_id, "components": components}
        text = components.get("minecraft:item_name") or components.get("minecraft:custom_name")
        if isinstance(text, str):
            try:
                text = json.loads(text)
            except (ValueError, TypeError):
                pass
        if isinstance(text, dict):
            result["display_name"] = self.translations.get(text.get("translate"), text.get("text", ""))
        elif isinstance(text, str):
            result["display_name"] = text
        if "minecraft:custom_model_data" in components:
            result["custom_model_data"] = components["minecraft:custom_model_data"]
        if "minecraft:item_model" in components:
            result["item_model"] = components["minecraft:item_model"]
        return result
