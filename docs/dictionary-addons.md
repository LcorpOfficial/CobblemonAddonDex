# Dictionary metadata for addon authors

The Dictionary reads base Showdown definitions and enabled addon files under
`data/<namespace>/moves/`, `abilities/` and `held_items/` (`.js` or `.json`).
Nested paths such as `data/laserdex/mega_showdown/showdown/moves/` work too.
Item names, descriptions and icons also use the enabled resource packs.
Configured `data/<namespace>/tms/*.json` files with a `moveName` supply the 💿 badge;
a Pokémon's TM learnset alone does not make a move a configured TM.

## Describe custom mechanics

Put a JSON file at **`data/<namespace>/dex_dictionary/<name>.json`** inside an
addon folder, ZIP or JAR. The file is loaded only while that addon is enabled.
Multiple files merge in path order; later addons take priority.

The [Laser's Dictionary Definitions example](../addons/zz-lasers-dictionary-definitions/data/laserdex/dex_dictionary/definitions.json)
is a separate toggle under **Addons**. Enable it alongside Laser's Additions or
Laser's Fakemon Pack to see custom flag descriptions and move fields in the Dictionary.

Use this to name and explain custom flags, volatiles, weather, terrain and other
mechanics supplied by mods such as Mega Showdown. These files provide website
reference data; the corresponding Minecraft mod must implement the battle logic.
Descriptions of scripted behavior should come from the addon author: the dex does
not infer arbitrary JavaScript battle hooks.

```json
{
  "version": 1,
  "terms": {
    "flags": {
      "astral": {
        "name": "Astral move",
        "description": "Interacts with the addon's Astral Ward ability."
      }
    },
    "volatiles": {
      "astraldaze": {
        "name": "Astral Daze",
        "description": "The affected Pokémon cannot recover HP for two turns."
      }
    },
    "weathers": {
      "starfield": {
        "name": "Starfield",
        "description": "Boosts this addon's Astral moves."
      }
    },
    "zMoveEffects": {
      "starblessing": {
        "name": "Star Blessing",
        "description": "Fully restores the user's HP and sets Starfield."
      }
    },
    "customFields": {
      "energyCost": { "name": "Energy cost" }
    }
  },
  "moves": {
    "starburst": {
      "name": "Starburst",
      "description": "An astral attack that can leave the target dazed.",
      "type": "Psychic",
      "category": "Special",
      "basePower": 90,
      "accuracy": 100,
      "pp": 10,
      "priority": 0,
      "target": "normal",
      "flags": { "protect": 1, "astral": 1 },
      "secondary": { "chance": 30, "volatileStatus": "astraldaze" },
      "weather": "starfield",
      "zMove": { "basePower": 175, "effect": "starblessing" },
      "maxMove": { "basePower": 130 },
      "customFields": { "energyCost": 2 }
    }
  },
  "abilities": {
    "astralward": {
      "name": "Astral Ward",
      "description": "Reduces damage from Astral moves."
    }
  },
  "held_items": {
    "example:star_charm": {
      "showdownId": "starcharm",
      "name": "Star Charm",
      "description": "Boosts the power of Astral moves.",
      "functional": true
    }
  }
}
```

The example mechanics above are illustrative, not built-in game mechanics.

## Supported fields

- `moves`, `abilities` and `held_items` are maps of IDs to reference data. You can
  add entries for effects implemented by a compiled mod, or provide descriptions
  and extra fields for definitions discovered in scripts.
- Metadata patches preserve unspecified top-level fields. Specified fields replace
  earlier values: `"flags": {}` clears flags, and `"secondary": null` clears a
  secondary effect. Native definition files replace entries unless they specify
  `"inherit": true`, which preserves unspecified top-level fields.
- Set top-level `"patchExisting": true` on a definitions file to apply its entry
  fields only to records already loaded from base data or earlier addons. Give a
  companion pack a later-sorting folder name so it loads after the packs it documents.
- Standard move fields include power, accuracy, PP, priority, target, flags,
  `zMove`, `maxMove`, `secondary`/`secondaries`, stat boosts, status/volatile
  effects, weather/terrain, side/slot/field conditions, healing, drain, recoil,
  multihit and switching effects. Explicit Z/Max powers override standard
  Showdown calculations. Status moves have no automatically generated powers.
- Supported `terms` groups are `flags`, `volatiles`, `statuses`, `weathers`,
  `terrains`, `sideConditions`, `slotConditions`, `pseudoWeathers`, `zMoveEffects`,
  `targets` and `customFields`. A term can be a string label or an object containing
  `name` and `description`. Unknown IDs remain visible with a basic readable label.
- `customFields` on an entry is a map of labels/term IDs to values. For extra
  explanation, use `{"value": 2, "name": "Energy cost", "description": "Spent per use."}`.
- Held-item metadata uses a Minecraft item ID as its key, or supplies `item`/
  `item_id` explicitly. Use `showdownId` if its battle ID differs from its item ID.
  Optional `item_model` and `custom_model_data` select custom item appearances.
  `"functional": false` excludes decorative or unimplemented items.

Functional held items are discovered by matching battle definitions to available
item names/assets, plus Cobblemon's `held/is_held_item` tag. Metadata can explicitly
provide items implemented by other mods. Missing icons use the site's fallback.
Decorative held cosmetics and Poké Balls are not automatically listed as battle
items. The **Include base Cobblemon** switch shows the full combined dictionary;
turning it off shows only entries contributed by enabled addons.

Restart the site after changing installed packs. Dictionary selections are cached
separately from Pokémon entries; addon/source/parser changes invalidate those caches.

Move field semantics and calculated powers follow the
[Showdown move definitions](https://github.com/smogon/pokemon-showdown/blob/master/sim/dex-moves.ts).
