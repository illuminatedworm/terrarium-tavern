"""Responses input formats. Execution and permissions use the ordinary tool arguments."""

import json

TEXT_EDITS = frozenset({"set_text_field", "edit_document_text"})
TEXT_END = "*** End Text"


def custom_tool(name: str, description: str, *, grammar: str | None = None) -> dict:
    return {
        "type": "custom",
        "name": name,
        "description": description,
        "format": {"type": "grammar", "syntax": "regex", "definition": grammar}
        if grammar is not None
        else {"type": "text"},
    }


def _edit_header(pairs: list[tuple[str, object]]) -> dict:
    header = dict(pairs)
    if len(header) != len(pairs) or "text" in header:
        raise ValueError("ambiguous edit header")
    for key, value in pairs:
        if value is not None and not isinstance(value, str):
            raise ValueError("invalid edit metadata")
        # JSON escapes can introduce unpaired surrogates in an otherwise
        # valid UTF-8 tool input. Never put them in a saved tool exchange.
        key.encode()
        if value is not None:
            value.encode()
    return header


def _edit_arguments(raw: str) -> dict:
    # A missing terminator is never a request to clear a field. Keep the
    # original input in a non-executable shape for a paired, correctable error.
    invalid = {"input": raw}
    line, _, body = raw.partition("\n")
    newline = "\r\n" if line.endswith("\r") else "\n"
    suffix = newline + TEXT_END
    body = body.removesuffix("\r\n") if body.endswith("\r\n") else body.removesuffix("\n")
    if not body.endswith(suffix):
        return invalid
    try:
        header = json.loads(line, object_pairs_hook=_edit_header)
    except (ValueError, RecursionError):
        return invalid
    if not isinstance(header, dict):
        return invalid
    # Remove only the framing. Earlier markers, literal escapes, leading
    # spaces and all authored line endings belong to the document.
    return {**header, "text": body[: -len(suffix)]}


def custom_arguments(name: str, raw: str) -> dict:
    if name in TEXT_EDITS:
        return _edit_arguments(raw)
    if name == "roll_dice":
        from tavern.scripting.calculation import dice_arguments

        return dice_arguments(raw)
    # JSON-looking prose and handoff notes are literal, including whitespace.
    return {"content": raw}
