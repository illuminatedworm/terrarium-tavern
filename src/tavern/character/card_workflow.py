"""Portable card workflow metadata and deterministic validation (no script execution)."""

import json
import re

from tavern.character.card_initialization_diagnostics import initialization_warnings
from tavern.character.card_regex_diagnostics import regex_warnings
from tavern.character.card_status_diagnostics import status_display_warnings
from tavern.character.card_template_diagnostics import template_warnings
from tavern.character.cards import (
    MAX_BYTES,
    card_scripts,
    card_view,
    is_initvar,
    lore_entries,
    validate_card_fields,
)
from tavern.character.lore_purpose import NARRATIVE, lore_purpose, validate_lore_purposes


def validate_document(document: dict) -> list[dict]:
    """Validate an edited document and return its read-only entries for diagnostics."""
    if len(json.dumps(document, ensure_ascii=False, allow_nan=False).encode()) > MAX_BYTES:
        raise ValueError("角色卡超过 32 MiB")
    validate_card_fields(document)
    card_scripts(document)
    validate_lore_purposes(card_view(document).get("character_book"))
    return lore_entries(document, read_only=True)


def validation_report(document: dict) -> dict:
    try:
        entries = validate_document(document)
    except (ValueError, TypeError, KeyError) as error:
        return {"valid": False, "errors": [str(error)], "warnings": [], "adapted": False}
    return diagnostics(document, entries)


def diagnostics(document: dict, entries: list[dict]) -> dict:
    """Report semantic issues after structural validation has succeeded."""
    warnings = []
    if len({e["id"] for e in entries}) != len(entries):
        return {
            "valid": False,
            "errors": ["世界书存在重复的条目身份，请核对冲突条目"],
            "warnings": [],
            "adapted": False,
        }
    marker = re.compile(
        r"<(?:initvar|UpdateVariable|JSONPatch)\b|_\.(?:set|add|insert|delete|move)\s*\("
        r"|StatusPlaceHolder|getMvuData|getAllVariables|stat_data",
        re.I,
    )
    # Existing inline MVU initialization stays outside ordinary adaptation;
    # model-written status displays have separate, advisory diagnostics.
    for index, entry in enumerate(entries, 1):
        if (
            lore_purpose(entry) == NARRATIVE
            and not is_initvar(entry)
            and marker.search(entry.get("content", ""))
        ):
            warnings.append(f"世界书第 {index} 条叙事条目可能包含变量规则，请确认或拆分")
    warnings.extend(status_display_warnings(document, entries))
    warnings.extend(regex_warnings(document))
    warnings.extend(initialization_warnings(document))
    warnings.extend(template_warnings(document, entries))
    return {
        "valid": True,
        "errors": [],
        "warnings": warnings,
        "adapted": not warnings,
    }
