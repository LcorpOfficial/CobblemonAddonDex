"""Distinguish Minecraft resource namespaces from punctuation in names."""

import re


def strip_resource_namespace(value: str) -> str:
    text = str(value or "").strip()
    if re.fullmatch(r"type\s*:\s*null", text, flags=re.IGNORECASE):
        return text
    return re.sub(r"^[a-z0-9_.-]+:(?=\S)", "", text, count=1, flags=re.IGNORECASE)
