"""Human-friendly text helpers for spoken JARVIS replies.

This module is intentionally pure and dependency-free so both the orchestrator
and tests can rely on it:

* :func:`format_spoken_datetime` renders a date/time the way a person would say
  it instead of leaking ISO ``T``/offset syntax into speech.
* :func:`strip_model_artifacts` removes leaked structured-output wrappers
  (``(tool_calls=[],"text":"...")``, Python dict reprs, raw tool JSON) while
  extracting any inner natural-language ``text`` and preserving ordinary prose
  and code fences.
* :func:`is_confirmation_utterance` / :func:`is_confirmation_question` detect
  confirmations and confirmation-seeking assistant questions (English and
  common Hindi/Hinglish phrasing).
* :func:`humanize_reply` applies artifact stripping and whitespace cleanup.
"""

from __future__ import annotations

import ast
import contextlib
import json
import re
import unicodedata
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "CONFIRMATION_QUESTION_PATTERN",
    "format_spoken_datetime",
    "humanize_reply",
    "is_confirmation_question",
    "is_confirmation_utterance",
    "strip_model_artifacts",
]

_WEEKDAYS: Final[tuple[str, ...]] = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
_MONTHS: Final[tuple[str, ...]] = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_OFFSET_TZ_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:(?:UTC|GMT)\s*)?([+-])(\d{1,2})(?::?(\d{2}))?$",
    re.IGNORECASE,
)
_FIXED_TZ_ALIASES: Final[dict[str, tzinfo]] = {
    "utc": UTC,
    "gmt": UTC,
    "z": UTC,
    "utc+0": UTC,
    "utc+00:00": UTC,
    "etc/utc": UTC,
}


# ---------------------------------------------------------------------------
# Spoken date/time formatting
# ---------------------------------------------------------------------------

_MAX_TZ_HOURS: Final[int] = 23
_MAX_TZ_MINUTES: Final[int] = 59
_NOON_HOUR: Final[int] = 12


def _resolve_offset_timezone(offset_match: re.Match[str]) -> tzinfo | None:
    sign = -1 if offset_match.group(1) == "-" else 1
    hours = int(offset_match.group(2))
    minutes = int(offset_match.group(3) or 0)
    if hours > _MAX_TZ_HOURS or minutes > _MAX_TZ_MINUTES:
        return None
    delta = timedelta(hours=hours, minutes=minutes) * sign
    try:
        return timezone(delta)
    except ValueError:
        return None


def _resolve_timezone(tz_name: str | None) -> tzinfo | None:
    """Resolve a timezone name/offset, returning ``None`` for local fallback."""
    if not tz_name or not tz_name.strip():
        return None
    candidate = tz_name.strip()
    alias = _FIXED_TZ_ALIASES.get(candidate.lower())
    if alias is not None:
        return alias
    offset_match = _OFFSET_TZ_RE.match(candidate)
    if offset_match is not None:
        return _resolve_offset_timezone(offset_match)
    try:
        return ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _parse_iso_datetime(raw: str) -> datetime | None:
    """Parse an ISO-ish datetime string, returning ``None`` when unparseable."""
    text = raw.strip()
    if not text:
        return None
    candidate = text
    if candidate.upper().endswith(" UTC"):
        candidate = f"{candidate[:-4].strip()}+00:00"
    elif candidate.endswith(("Z", "z")):
        candidate = f"{candidate[:-1]}+00:00"
    with contextlib.suppress(ValueError):
        return datetime.fromisoformat(candidate)
    return None


def _to_display_datetime(value: datetime, target: tzinfo | None) -> datetime:
    """Convert to the display timezone.

    Naive datetimes are treated as wall-clock local time (or target-zone wall
    time when an explicit timezone was requested requires no shifting). Aware
    datetimes are converted to ``target`` or the system local zone.
    """
    if value.tzinfo is None:
        if target is not None:
            return value.replace(tzinfo=target)
        return value
    if target is not None:
        return value.astimezone(target)
    return value.astimezone()


def _render_spoken_datetime(value: datetime) -> str:
    hour24 = value.hour
    suffix = "AM" if hour24 < _NOON_HOUR else "PM"
    hour12 = hour24 % _NOON_HOUR
    if hour12 == 0:
        hour12 = _NOON_HOUR
    weekday = _WEEKDAYS[value.weekday()]
    month = _MONTHS[value.month - 1]
    return (
        f"It's {weekday}, {value.day} {month} {value.year}, {hour12}:{value.minute:02d} {suffix}."
    )


def format_spoken_datetime(
    value: datetime | str | None = None,
    *,
    tz_name: str | None = None,
) -> str:
    """Format a datetime for speech, e.g. ``It's Thursday, 17 December 2026, 9:34 PM.``

    Accepts a naive/aware :class:`datetime`, an ISO string, or ``None`` (now).
    ``tz_name`` may be an IANA zone name or a fixed offset such as ``"+05:30"``
    or ``"UTC"``. Unparseable input falls back to the original value and an
    unknown timezone falls back to the system local timezone.
    """
    target = _resolve_timezone(tz_name)
    if value is None:
        current = datetime.now(tz=UTC)
        local = current.astimezone(target) if target is not None else current.astimezone()
        return _render_spoken_datetime(local)
    if isinstance(value, datetime):
        return _render_spoken_datetime(_to_display_datetime(value, target))
    if isinstance(value, str):
        parsed = _parse_iso_datetime(value)
        if parsed is None:
            return value
        return _render_spoken_datetime(_to_display_datetime(parsed, target))
    return str(value)


# ---------------------------------------------------------------------------
# Model artifact stripping
# ---------------------------------------------------------------------------

_TOOL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "tool_calls",
        "tool_call",
        "tool_id",
        "tool",
        "arguments",
        "args",
        "parameters",
        "verdict",
        "action",
        "script",
    }
)
_WRAPPER_KEYS: Final[frozenset[str]] = frozenset({"tool_calls", "tool_call"})
_MAX_STRIP_PASSES: Final[int] = 6
_FENCE_BLOCK_RE: Final[re.Pattern[str]] = re.compile(
    r"```.*?(?:```|$)|~~~.*?(?:~~~|$)",
    re.DOTALL,
)
_PLACEHOLDER_PREFIX: Final[str] = "\x00JARVIS_KEEP_"
_PLACEHOLDER_RE: Final[re.Pattern[str]] = re.compile(r"\x00JARVIS_KEEP_(\d+)\x00")
_LITERAL_TOOL_CALLS_RE: Final[re.Pattern[str]] = re.compile(
    r"\btool_calls\s*=",
    re.IGNORECASE,
)
_FENCE_ARTIFACT_HINT_RE: Final[re.Pattern[str]] = re.compile(
    r"""^(?:\(\s*tool_calls\s*=|tool_calls[ ]*=|\{\s*["']?tool_calls?["']?\s*:)""",
    re.IGNORECASE,
)
_FALLBACK_DICT_RE: Final[re.Pattern[str]] = re.compile(
    r"""\{\s*["']tool_calls?["']\s*:.*?\}\s*\)?""",
    re.DOTALL,
)
_FALLBACK_PAREN_RE: Final[re.Pattern[str]] = re.compile(
    r"\(\s*tool_calls\s*=.*?\)",
    re.DOTALL,
)
_FALLBACK_TEXT_RE: Final[re.Pattern[str]] = re.compile(
    r"""["']?text["']?\s*[:=]\s*"""
    r"""(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)'|([^,)}\n]+))""",
    re.IGNORECASE,
)
_RESIDUAL_ASSIGN_RE: Final[re.Pattern[str]] = re.compile(
    r"\btool_calls\s*=\s*\[[^\]]*\]",
    re.IGNORECASE,
)
_MIN_QUOTED_LEN: Final[int] = 2
_TOOL_CALLS_BEFORE_RE: Final[re.Pattern[str]] = re.compile(
    r"\btool_calls\s*=\s*$",
    re.IGNORECASE,
)


def _parse_literal(raw: str) -> object | None:
    """Parse JSON or a Python literal, returning ``None`` when neither works."""
    with contextlib.suppress(ValueError, TypeError):
        parsed_json: object = json.loads(raw)
        return parsed_json
    try:
        parsed_python: object = ast.literal_eval(raw)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None
    return parsed_python


def _is_tool_shaped_dict(obj: dict[object, object]) -> bool:
    return bool(set(obj.keys()) & _TOOL_KEYS)


def _dict_payload(parsed: dict[object, object]) -> str | None:
    """Return extracted ``text`` (or empty string) for wrappers, else ``None``."""
    if not _is_tool_shaped_dict(parsed):
        return None
    if "text" in parsed:
        text_value = parsed["text"]
        if isinstance(text_value, str):
            return text_value
        if text_value is None:
            return ""
        return str(text_value)
    return ""


def _list_payload(parsed: list[object]) -> str | None:
    """Return extracted text for a list of wrappers/tool calls, else ``None``."""
    if not parsed:
        return None
    texts: list[str] = []
    for item in parsed:
        if not isinstance(item, dict):
            return None
        payload = _dict_payload(item)
        if payload is None:
            return None
        if payload:
            texts.append(payload)
    return " ".join(texts)


def _find_balanced_end(text: str, start: int, open_char: str, close_char: str) -> int:
    """Return the index of the matching closer for ``text[start]`` or ``-1``."""
    depth = 0
    quote = ""
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in "\"'":
            quote = char
        elif char == open_char:
            depth += 1
        elif char == close_char:
            depth -= 1
            if depth == 0:
                return index
    return -1


def _expand_enclosing_parens(text: str, start: int, stop: int) -> tuple[int, int]:
    """Include wrapping ``( ... )`` around an artifact in the removal range."""
    left = start - 1
    while left >= 0 and text[left].isspace():
        left -= 1
    right = stop
    while right < len(text) and text[right].isspace():
        right += 1
    if left >= 0 and text[left] == "(" and right < len(text) and text[right] == ")":
        return left, right + 1
    return start, stop


def _wrapping_parens(text: str, start: int) -> tuple[int, int] | None:
    """Return ``(open_index, close_index)`` when ``start`` sits inside parens."""
    left = start - 1
    while left >= 0 and text[left].isspace():
        left -= 1
    if left < 0 or text[left] != "(":
        return None
    close = _find_balanced_end(text, left, "(", ")")
    if close == -1:
        return None
    return left, close


def _strip_structured_wrappers(text: str) -> tuple[str, bool]:
    """Replace tool-shaped dict/list literals with their inner text."""
    parts: list[str] = []
    cursor = 0
    index = 0
    changed = False
    length = len(text)
    while index < length:
        char = text[index]
        if char not in "{[":
            index += 1
            continue
        close_char = "}" if char == "{" else "]"
        end = _find_balanced_end(text, index, char, close_char)
        if end == -1:
            index += 1
            continue
        if char == "[" and _TOOL_CALLS_BEFORE_RE.search(text[max(0, index - 40) : index]):
            # The assignment pass handles '(tool_calls=[...],"text":"...")'
            # atomically; do not consume just its nested list.
            index = end + 1
            continue
        parsed = _parse_literal(text[index : end + 1])
        payload: str | None
        if isinstance(parsed, dict):
            payload = _dict_payload(parsed)
        elif isinstance(parsed, list):
            payload = _list_payload(parsed)
        else:
            payload = None
        if payload is None:
            if isinstance(parsed, (dict, list)):
                # Preserve ordinary JSON/literals wholly instead of scanning
                # nested values and damaging the structure.
                index = end + 1
            else:
                index += 1
            continue
        start, stop = _expand_enclosing_parens(text, index, end + 1)
        if start < cursor:
            start, stop = index, end + 1
        parts.append(text[cursor:start])
        parts.append(payload)
        cursor = stop
        index = stop
        changed = True
    if not changed:
        return text, False
    parts.append(text[cursor:])
    return "".join(parts), True


def _unescape_fallback(inner: str) -> str:
    replacements = {
        "n": "\n",
        "r": "\r",
        "t": "\t",
        '"': '"',
        "'": "'",
        "\\": "\\",
        "/": "/",
    }
    out: list[str] = []
    index = 0
    while index < len(inner):
        if inner[index] == "\\" and index + 1 < len(inner):
            nxt = inner[index + 1]
            if nxt in replacements:
                out.append(replacements[nxt])
                index += 2
                continue
        out.append(inner[index])
        index += 1
    return "".join(out)


def _decode_quoted(raw: str) -> str:
    """Decode a JSON/Python quoted string literal, with a tolerant fallback."""
    if raw.startswith('"'):
        with contextlib.suppress(ValueError, TypeError):
            parsed_json: object = json.loads(raw)
            if isinstance(parsed_json, str):
                return parsed_json
    with contextlib.suppress(ValueError, SyntaxError, TypeError):
        parsed_python: object = ast.literal_eval(raw)
        if isinstance(parsed_python, str):
            return parsed_python
    is_quoted = len(raw) >= _MIN_QUOTED_LEN and raw[0] in "\"'" and raw[-1] == raw[0]
    if is_quoted:
        return _unescape_fallback(raw[1:-1])
    return _unescape_fallback(raw)


def _read_quoted(text: str, start: int) -> tuple[str, int] | None:
    """Read a single- or double-quoted literal starting at ``text[start]``."""
    if start >= len(text) or text[start] not in "\"'":
        return None
    quote = text[start]
    escaped = False
    index = start + 1
    while index < len(text):
        char = text[index]
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == quote:
            raw = text[start : index + 1]
            return _decode_quoted(raw), index + 1
        index += 1
    # Unterminated string: consume the rest as the value rather than leaving
    # wrapper syntax behind.
    return _unescape_fallback(text[start + 1 :]), len(text)


_FIELD_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r"""\s*(?:["']([^"']+)["']|([A-Za-z_][A-Za-z0-9_-]*))\s*[:=]\s*"""
)


def _read_field_value(text: str, start: int) -> tuple[str, int] | None:  # noqa: PLR0911, PLR0912 - explicit parser
    """Read one field value (quoted, bracketed, or bare) and return (value, end)."""
    if start >= len(text):
        return None
    char = text[start]
    if char in "\"'":
        quoted = _read_quoted(text, start)
        if quoted is None:
            return None
        return quoted
    if char in "[{(":
        close_char = {"[": "]", "{": "}", "(": ")"}[char]
        end = _find_balanced_end(text, start, char, close_char)
        if end == -1:
            return None
        return text[start : end + 1], end + 1
    index = start
    depth = 0
    quote = ""
    escaped = False
    while index < len(text):
        current = text[index]
        if quote:
            if escaped:
                escaped = False
            elif current == "\\":
                escaped = True
            elif current == quote:
                quote = ""
            index += 1
            continue
        if current in "\"'":
            quote = current
        elif current in "([{":
            depth += 1
        elif current in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif current in ",\n" and depth == 0:
            break
        index += 1
    value = text[start:index].strip()
    if not value:
        return None
    return value, index


def _parse_assignment_fields(content: str) -> str | None:  # noqa: PLR0911, PLR0912 - parser
    """Parse ``tool_calls=[...]`` plus extra key/value fields.

    Returns the inner ``text`` value (or empty string) when ``content`` is a
    wrapper field list, and ``None`` when it is not a wrapper at all.
    """
    index = 0
    length = len(content)
    found_tool_calls = False
    text_value = ""
    while True:
        while index < length and content[index].isspace():
            index += 1
        if index >= length:
            break
        key_match = _FIELD_KEY_RE.match(content, index)
        if key_match is None:
            return None
        key = (key_match.group(1) or key_match.group(2) or "").strip().lower()
        pos = key_match.end()
        if key in {"tool_calls", "tool_call"}:
            if pos >= length or content[pos] != "[":
                return None
            end = _find_balanced_end(content, pos, "[", "]")
            if end == -1:
                return None
            found_tool_calls = True
            pos = end + 1
        else:
            field_value = _read_field_value(content, pos)
            if field_value is None:
                return None
            value, pos = field_value
            if key == "text":
                text_value = value
        while pos < length and content[pos].isspace():
            pos += 1
        if pos >= length:
            break
        if content[pos] not in ",;":
            return None
        index = pos + 1
    if not found_tool_calls:
        return None
    return text_value


def _strip_trailing_assignment_fields(text: str, start: int) -> tuple[str, int]:
    """Consume comma-separated fields after ``tool_calls=[...]``."""
    payload = ""
    stop = start
    cursor = start
    while True:
        pos = cursor
        while pos < len(text) and text[pos].isspace():
            pos += 1
        if pos >= len(text) or text[pos] not in ",;":
            break
        pos += 1
        key_match = _FIELD_KEY_RE.match(text, pos)
        if key_match is None:
            break
        key = (key_match.group(1) or key_match.group(2) or "").strip().lower()
        field_value = _read_field_value(text, key_match.end())
        if field_value is None:
            break
        value, cursor = field_value
        stop = cursor
        if key == "text":
            payload = value
    return payload, stop


def _strip_assignments(text: str) -> tuple[str, bool]:
    """Strip literal ``tool_calls=[...]`` / ``(tool_calls=[],"text":"...")``."""
    parts: list[str] = []
    cursor = 0
    search_from = 0
    changed = False
    while True:
        match = _LITERAL_TOOL_CALLS_RE.search(text, search_from)
        if match is None:
            break
        start = match.start()
        if start < cursor:
            search_from = match.end()
            continue
        pos = match.end()
        while pos < len(text) and text[pos].isspace():
            pos += 1
        payload = ""
        stop = match.end()
        if pos < len(text) and text[pos] == "[":
            end = _find_balanced_end(text, pos, "[", "]")
            if end == -1:
                stop = match.end()
            else:
                parens = _wrapping_parens(text, start)
                if parens is not None and parens[0] >= cursor:
                    left, close = parens
                    parsed_text = _parse_assignment_fields(text[left + 1 : close])
                    if parsed_text is not None:
                        start, stop = left, close + 1
                        payload = parsed_text
                        parts.append(text[cursor:start])
                        parts.append(payload)
                        cursor = stop
                        search_from = max(stop, match.end())
                        changed = True
                        continue
                stop = end + 1
                payload, stop = _strip_trailing_assignment_fields(text, stop)
        label_start, label_stop = _expand_enclosing_parens(text, start, stop)
        if label_start >= cursor:
            start, stop = label_start, label_stop
        parts.append(text[cursor:start])
        parts.append(payload)
        cursor = stop
        search_from = max(stop, match.end())
        changed = True
    if not changed:
        return text, False
    parts.append(text[cursor:])
    return "".join(parts), True


def _extract_fragment_text(fragment: str) -> str:
    match = _FALLBACK_TEXT_RE.search(fragment)
    if match is None:
        return ""
    double_quoted, single_quoted, bare = match.groups()
    if double_quoted is not None:
        return _decode_quoted(f'"{double_quoted}"')
    if single_quoted is not None:
        return _decode_quoted(f"'{single_quoted}'")
    return (bare or "").strip()


def _residual_cleanup(text: str) -> str:
    """Remove any leftover wrapper syntax that the structured passes missed."""
    if "tool_calls" in text.lower():
        text = _FALLBACK_DICT_RE.sub(lambda match: _extract_fragment_text(match.group(0)), text)
        text = _FALLBACK_PAREN_RE.sub(lambda match: _extract_fragment_text(match.group(0)), text)
        text = _RESIDUAL_ASSIGN_RE.sub("", text)
    return text


def _strip_core(text: str) -> str:
    """Strip artifacts from prose (fences already masked out)."""
    for _ in range(_MAX_STRIP_PASSES):
        before = text
        text, _ = _strip_structured_wrappers(text)
        text, _ = _strip_assignments(text)
        if text == before:
            break
    return _residual_cleanup(text)


def _strip_fence_markers(block: str) -> str:
    """Return the inner content of a fenced code block."""
    marker = block[:3]
    body = block[3:]
    stripped = body.rstrip()
    if stripped.endswith(marker):
        body = stripped[:-3]
    newline = body.find("\n")
    if newline != -1:
        return body[newline + 1 :]
    return re.sub(r"^[A-Za-z0-9_+.-]*\s*", "", body, count=1)


def _looks_like_tool_artifact(inner: str) -> bool:
    stripped = inner.strip()
    if not stripped:
        return False
    parsed = _parse_literal(stripped)
    if isinstance(parsed, dict) and _dict_payload(parsed) is not None:
        return True
    if isinstance(parsed, list) and _list_payload(parsed) is not None:
        return True
    return bool(_FENCE_ARTIFACT_HINT_RE.match(stripped))


def _mask_fences(text: str) -> tuple[str, list[str]]:
    """Mask ordinary code fences and strip tool-shaped fenced blocks."""
    kept: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        block = match.group(0)
        inner = _strip_fence_markers(block)
        if _looks_like_tool_artifact(inner):
            payload = _strip_core(inner).strip()
            if not payload:
                return ""
            source = match.string
            prefix = " " if match.start() > 0 and source[match.start() - 1].isalnum() else ""
            suffix = " " if match.end() < len(source) and source[match.end()].isalnum() else ""
            return f"{prefix}{payload}{suffix}"
        kept.append(block)
        return f"{_PLACEHOLDER_PREFIX}{len(kept) - 1}\x00"

    masked = _FENCE_BLOCK_RE.sub(_replace, text)
    return masked, kept


def _restore_fences(text: str, kept: list[str]) -> str:
    if not kept:
        return text
    return _PLACEHOLDER_RE.sub(lambda match: kept[int(match.group(1))], text)


def _normalize_prose_whitespace(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def strip_model_artifacts(text: str) -> str:
    """Remove leaked structured-output wrappers from model text.

    Extracts the inner ``text`` from literal artifacts such as
    ``(tool_calls=[],"text":"...")``, ``{'tool_calls': [], 'text': '...'}``,
    fenced/unfenced JSON wrapper objects, and strips raw tool-call JSON/list
    payloads. Ordinary prose, ordinary JSON values, and ordinary code fences
    are preserved.
    """
    if not text:
        return ""
    masked, kept = _mask_fences(text)
    cleaned = _strip_core(masked)
    cleaned = _normalize_prose_whitespace(cleaned)
    cleaned = _restore_fences(cleaned, kept)
    return cleaned.strip()


def _collapse_reply_whitespace(text: str) -> str:
    parts: list[str] = []
    cursor = 0
    for match in _FENCE_BLOCK_RE.finditer(text):
        parts.append(re.sub(r"\s+", " ", text[cursor : match.start()]))
        parts.append(match.group(0))
        cursor = match.end()
    parts.append(re.sub(r"\s+", " ", text[cursor:]))
    return "".join(parts).strip()


def humanize_reply(text: str) -> str:
    """Return clean, human-speakable reply text.

    Strips model artifacts, extracts inner text, and collapses whitespace
    outside code fences. Confirmation-loop policy stays in the orchestrator.
    """
    cleaned = strip_model_artifacts(text)
    if not cleaned:
        return ""
    return _collapse_reply_whitespace(cleaned)


# ---------------------------------------------------------------------------
# Confirmation detection
# ---------------------------------------------------------------------------

CONFIRMATION_QUESTION_PATTERN: Final[str] = (
    r"(?:"
    r"\bplease\s+(?:confirm|verify|approve)\b"
    r"|\bconfirm\s+(?:if|that|whether|before)\b"
    r"|\bconfirm\s*\?"
    r"|\b(?:would|do)\s+you\s+(?:like\s+me\s+to|want\s+me\s+to)\b"
    r"|\bdo\s+you\s+want\s+me\s+to\b"
    r"|\bwant\s+me\s+to\b"
    r"|(?:^|[.!?,;]\s*|\n)\s*"
    r"(?:(?:ok(?:ay)?|so|now|then|and|but|please),?\s+)*"
    r"(?:shall|should)\s+(?:i|we)\b"
    r"|\bmay\s+i\s+(?:proceed|go\s+ahead)\b"
    r"|\bcan\s+i\s+(?:proceed|go\s+ahead)\b"
    r"|\b(?:is|was)\s+(?:this|that|it)\s+(?:correct|right|okay|ok|fine)\b"
    r"|\b(?:need|require|awaiting|waiting\s+for)\s+your\s+"
    r"(?:confirmation|approval|permission|go-ahead)\b"
    r"|\bsay\s+(?:confirm|yes)\b"
    r"|\blet\s+me\s+know\s+(?:if|whether)\s+you\s+(?:want|would\s+like)\b"
    r"|\b(?:okay|ok)\s+to\s+proceed\b"
    r"|\bgood\s+to\s+go\b"
    r"|\b(?:thik|theek|sahi)\s+hai\s*\?"
    r"|\bkya\s+(?:main|mein)\s+(?:aage\s+)?(?:badhu|badhun|badhoon|karu|karun)\b"
    r")"
)
_CONFIRMATION_QUESTION_RE: Final[re.Pattern[str]] = re.compile(
    CONFIRMATION_QUESTION_PATTERN,
    re.IGNORECASE,
)

_CONFIRMATION_STRONG_TOKENS: Final[frozenset[str]] = frozenset(
    {
        # English
        "yes",
        "yeah",
        "yep",
        "yup",
        "ya",
        "y",
        "yea",
        "yah",
        "sure",
        "ok",
        "okay",
        "k",
        "alright",
        "allright",
        "correct",
        "confirm",
        "confirmed",
        "approve",
        "approved",
        "proceed",
        "absolutely",
        "definitely",
        "affirmative",
        "roger",
        "right",
        "true",
        "fine",
        "great",
        "perfect",
        # Roman Hindi / Hinglish
        "haan",
        "haa",
        "han",
        "ha",
        "ji",
        "jee",
        "bilkul",
        "zaroor",
        "zarur",
        "zarooor",
        "theek",
        "thik",
        "thk",
        "sahi",
        "chalega",
        "chalo",
        "chal",
        "kar",
        "karo",
        "kro",
        "kardo",
        "dijiye",
        "kijiye",
        # Devanagari Hindi
        "हाँ",
        "हां",
        "हा",
        "जी",
        "बिल्कुल",
        "ज़रूर",
        "जरूर",
        "ठीक",
        "सही",
        "चलो",
        "चलेगा",
        "करो",
        "कीजिए",
        "दीजिए",
        "कर",
    }
)
_CONFIRMATION_ALLOWED_TOKENS: Final[frozenset[str]] = _CONFIRMATION_STRONG_TOKENS | frozenset(
    {
        # English fillers / action words used with confirmations
        "please",
        "pls",
        "plz",
        "and",
        "now",
        "go",
        "ahead",
        "do",
        "it",
        "that",
        "this",
        "thats",
        "that's",
        "lets",
        "let's",
        "for",
        "on",
        "carry",
        "make",
        "so",
        "thing",
        "of",
        "course",
        "thanks",
        "thank",
        "you",
        "yaar",
        "bhai",
        "sounds",
        "good",
        "works",
        "me",
        "is",
        "are",
        "they",
        "we",
        # Roman Hindi / Hinglish action words
        "aage",
        "badho",
        "badh",
        "badhiye",
        "de",
        "jao",
        "ja",
        "jaaye",
        "jaye",
        "ho",
        "hai",
        "hain",
        "h",
        "abhi",
        "ab",
        # Devanagari Hindi fillers / action words
        "कृपया",
        "अब",
        "अभी",
        "आगे",
        "बढ़ो",
        "बढ़",
        "बढ़िए",
        "दो",
        "जाओ",
        "जाएं",
        "हो",
        "है",
        "हैं",
    }
)
_CONFIRMATION_NEGATIVE_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "no",
        "nope",
        "nah",
        "nahi",
        "nahin",
        "nai",
        "n",
        "na",
        "not",
        "never",
        "dont",
        "doesnt",
        "isnt",
        "wont",
        "cant",
        "didnt",
        "shouldnt",
        "wouldnt",
        "couldnt",
        "mat",
        "cancel",
        "cancelled",
        "canceled",
        "stop",
        "abort",
        "wait",
        "ruko",
        "ruk",
        "later",
        "baad",
        "skip",
        "decline",
        "deny",
        "refuse",
        "negative",
        "wrong",
        "galat",
        "नहीं",
        "नही",
        "ना",
        "न",
        "मत",
        "रुको",
        "रुक",
        "बाद",
        "रद्द",
        "कैंसिल",
    }
)
_MAX_CONFIRMATION_TOKENS: Final[int] = 10
_CONFIRMATION_PHRASES: Final[tuple[tuple[str, ...], ...]] = (
    ("go", "ahead"),
    ("do", "it"),
    ("do", "that"),
    ("please", "do"),
    ("go", "for", "it"),
    ("lets", "do", "it"),
    ("kar", "do"),
    ("aage", "badho"),
    ("aage", "badh"),
    ("aage", "badhiye"),
    ("please", "proceed"),
    ("make", "it", "so"),
    ("go", "on"),
    ("carry", "on"),
    ("sure", "thing"),
    ("of", "course"),
    ("sounds", "good"),
    ("works", "for", "me"),
    ("कर", "दो"),
    ("आगे", "बढ़ो"),
    ("आगे", "बढ़"),
    ("आगे", "बढ़िए"),
)


def _normalize_utterance(text: str) -> str:
    """Lowercase and strip punctuation while keeping letters/marks/spaces."""
    lowered = text.lower().replace("\u2019", "'").replace("\u2018", "'").replace("'", "")
    chars: list[str] = []
    for char in lowered:
        category = unicodedata.category(char)
        if char.isalnum() or char.isspace() or category.startswith("M"):
            chars.append(char)
        else:
            chars.append(" ")
    return re.sub(r"\s+", " ", "".join(chars)).strip()


def _contains_sequence(tokens: list[str], phrase: tuple[str, ...]) -> bool:
    size = len(phrase)
    if size == 0 or size > len(tokens):
        return False
    return any(
        tuple(tokens[index : index + size]) == phrase for index in range(len(tokens) - size + 1)
    )


def is_confirmation_utterance(text: str) -> bool:
    """True when the user utterance is a yes/confirmation with no new request."""
    if not text or not text.strip():
        return False
    tokens = _normalize_utterance(text).split()
    if not tokens or len(tokens) > _MAX_CONFIRMATION_TOKENS:
        return False
    if any(token in _CONFIRMATION_NEGATIVE_TOKENS for token in tokens):
        return False
    allowed = all(token in _CONFIRMATION_ALLOWED_TOKENS for token in tokens)
    has_strong = any(token in _CONFIRMATION_STRONG_TOKENS for token in tokens)
    has_phrase = any(_contains_sequence(tokens, phrase) for phrase in _CONFIRMATION_PHRASES)
    return allowed and (has_strong or has_phrase)


def is_confirmation_question(text: str) -> bool:
    """True when an assistant message asks the user to confirm or approve."""
    if not text or not text.strip():
        return False
    normalized = re.sub(r"\s+", " ", text).strip()
    return bool(_CONFIRMATION_QUESTION_RE.search(normalized))
