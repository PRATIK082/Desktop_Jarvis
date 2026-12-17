"""Tolerant JSON-object extraction for structured LLM output.

Small local models sometimes wrap JSON in Markdown code fences or prose even
when asked for a bare JSON object. ``extract_json_object`` recovers the first
valid JSON object from raw, fenced, or embedded text and never raises.
"""

from __future__ import annotations

import json
import re
from typing import Any, cast

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def _parse_object(candidate: str) -> dict[str, Any] | None:
    """Parse ``candidate`` as JSON and return it only when it is an object."""
    try:
        parsed = json.loads(candidate)
    except (ValueError, TypeError, RecursionError):
        return None
    return cast(dict[str, Any], parsed) if isinstance(parsed, dict) else None


def _balanced_object(text: str, start: int) -> str | None:
    """Return the balanced ``{...}`` span beginning at ``start``, if any.

    Braces inside JSON strings and escaped quotes do not affect nesting depth.
    """
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def _first_object(text: str) -> dict[str, Any] | None:
    """Scan ``text`` left-to-right for the first parseable JSON object."""
    start = text.find("{")
    while start != -1:
        candidate = _balanced_object(text, start)
        if candidate is not None:
            parsed = _parse_object(candidate)
            if parsed is not None:
                return parsed
        start = text.find("{", start + 1)
    return None


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Return the first JSON object found in ``text``, or ``None``.

    Handles bare JSON objects, Markdown-fenced JSON, and JSON embedded in
    prose while respecting strings, escapes, and balanced braces. Malformed or
    non-object input yields ``None``; this function never raises.
    """
    try:
        if not isinstance(text, str) or not text.strip():
            return None
        direct = _parse_object(text.strip())
        if direct is not None:
            return direct
        for block in _FENCE_RE.findall(text):
            fenced = _parse_object(block.strip())
            if fenced is not None:
                return fenced
            found = _first_object(block)
            if found is not None:
                return found
        return _first_object(text)
    except Exception:  # noqa: BLE001 — tolerant parser contract: never raise
        return None
