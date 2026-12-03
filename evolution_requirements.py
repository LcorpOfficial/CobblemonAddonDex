"""Evolution restrictions enforced by addon code outside species JSON."""

from typing import Any


def with_blood_stone_event_requirement(requirements: Any) -> Any:
    """Include Fai's runtime Blood Moon lock on Bloodstone evolutions.

    Fai's Mythical Monstrosities' BloodMoonEvolutionLock checks the evolution
    target rather than adding a requirement to the species JSON. Its Bloodstone
    evolution paths therefore need this additional condition in the Dex.
    """
    items = requirements if isinstance(requirements, list) else [requirements]
    items = [item for item in items if isinstance(item, dict)]
    uses_blood_stone = any(
        requirement.get("variant") == "held_item"
        and requirement.get("itemCondition") == "faismythicalmonstrosities:bloodstone"
        for requirement in items
    )
    has_event = any(
        requirement.get("variant") == "lunar_event"
        and requirement.get("lunarEvent") == "blood_moon"
        for requirement in items
    )
    if not uses_blood_stone or has_event:
        return requirements
    return [*(requirements if isinstance(requirements, list) else items), {
        "variant": "lunar_event",
        "lunarEvent": "blood_moon",
        "__tooltip_lunarEvent": "Requires an active Blood Moon event from Fai's Mythical Monstrosities",
    }]
