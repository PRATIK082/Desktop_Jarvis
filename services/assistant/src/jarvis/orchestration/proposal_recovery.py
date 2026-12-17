"""Recover tool proposals from tolerant JSON or pseudo-tool text.

Small local models sometimes fail to honour the structured tool-plan schema:
they emit fenced JSON, ``action``/``args`` objects, OpenAI-style
``name``/``arguments`` objects, or plain pseudo-text lines such as
``act "open gmail" "click #1"``.  The helpers here
normalize those shapes into the orchestrator's canonical proposal shape:

    {"tool_calls": [{"tool_id": str, "arguments": dict}], "text": ""}

Nothing in this module raises on malformed input; callers get ``None`` when no
usable proposal can be recovered.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any, NamedTuple, cast

# Verbs understood by the desktop command-script grammar.  Used to avoid
# mistaking conversational prose that happens to start with "act" for a tool
# invocation when the arguments are unquoted.
_ACT_VERBS: frozenset[str] = frozenset(
    {
        "move",
        "click",
        "double",
        "drag",
        "scroll",
        "type",
        "press",
        "hold",
        "release",
        "wait",
        "inspect",
        "copy",
        "find",
        "open",
        "focus",
        "say",
        "done",
        "note",
        "point",
        "box",
        "highlight",
        "circle",
        "ellipse",
        "arrow",
        "step",
        "label",
        "clear",
        "task",
    }
)

_ARGUMENT_KEYS = ("arguments", "args", "parameters", "input")
# ``action`` is last so an explicit tool id still wins when both appear (for
# example inline ``{"tool_id": "editor_control", "action": "open_file"}``).
_TOOL_ID_KEYS = ("tool_id", "tool", "name", "tool_name", "action")
# Launch tools relax `required: ["name"]` to accept aliases, so recovery keeps
# a positional/inline app target instead of returning empty arguments.
_APP_LAUNCH_TOOL_IDS = frozenset({"open_application", "launch_app"})
_APP_LAUNCH_ARG_KEYS = ("name", "application", "app", "target")
# Tools whose schema has no required fields still accept a single positional
# or string value; map it to their primary argument key.
_PRIMARY_ARG_FALLBACKS: dict[str, str] = {
    "get_top_news": "query",
    "editor_control": "action",
}
# Optional schema fields recovery cannot infer from required_args alone.
_OPTIONAL_ARG_KEYS: dict[str, frozenset[str]] = {
    "get_top_news": frozenset({"query", "topic", "limit"}),
    "editor_control": frozenset({"action", "path", "query", "text", "title"}),
    "type_text": frozenset({"text"}),
}
# Second positional argument key for editor_control actions that take a target.
_EDITOR_POSITIONAL_TARGET_KEYS: dict[str, str] = {
    "open_file": "path",
    "quick_open": "path",
    "switch_tab": "path",
    "find_text": "query",
    "run_command": "query",
}
_EDITOR_POSITIONAL_MIN_TOKENS = 2
# Wrapper metadata fields that must not leak into inline tool arguments.
# Keys such as ``content``, ``index`` and ``role`` are real tool arguments for
# some production tools and are deliberately left alone.
_INLINE_METADATA_KEYS = frozenset(
    {
        "type",
        "id",
        "function",
        "function_call",
        "tool_calls",
        "tool_call",
        "thought",
        "reasoning",
        "explanation",
    }
)

_IDENTIFIER = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)\s*")
_KEY_VALUE_HEAD = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)\s*([:=])")
_BULLET = re.compile(r"^(?:[-*+>]\s+|\d+[.)]\s+)")
_CALL_PREFIX = re.compile(
    r"^(?:tool[\s_-]*call|call|invoke|action|tool|function)\s*[:>]\s*",
    re.IGNORECASE,
)


class _ArgToken(NamedTuple):
    text: str
    quoted: bool
    key: str | None = None


class _PseudoCall(NamedTuple):
    tool_id: str
    arguments: dict[str, Any]


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Return the first decodable JSON object embedded in *text*, or ``None``.

    Raw JSON, fenced code blocks, and objects embedded in prose are all
    handled.  Braces inside strings and escaped quotes are respected.
    """
    if not isinstance(text, str) or "{" not in text:
        return None
    return next(_iter_json_objects(text), None)


def _iter_json_objects(text: str) -> Iterator[dict[str, Any]]:
    last_close = text.rfind("}")
    if last_close < 0:
        return
    for start, char in enumerate(text):
        if char != "{" or start > last_close:
            continue
        candidate = _balanced_braces(text, start)
        if candidate is None:
            continue
        parsed = _load_json_dict(candidate)
        if parsed is not None:
            yield parsed


def _load_json_dict(candidate: str) -> dict[str, Any] | None:
    try:
        parsed: Any = json.loads(candidate, object_pairs_hook=_merge_json_pairs)
    except Exception:  # noqa: BLE001 - malformed candidate; keep scanning
        return None
    if isinstance(parsed, dict):
        return cast("dict[str, Any]", parsed)
    return None


def _merge_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a JSON object while salvaging duplicate tool-id-style keys.

    Models occasionally emit ``{"action": "editor_control", "action":
    "open_file", ...}`` where the first duplicate names the tool and the
    second is its argument.  Keep the first string under ``tool_id`` when a
    duplicate tool-id key is encountered.
    """
    merged: dict[str, Any] = {}
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen and key in _TOOL_ID_KEYS and key != "tool_id":
            first = seen[key]
            if isinstance(first, str) and first.strip() and "tool_id" not in merged:
                merged["tool_id"] = first
        merged[key] = value
        if key not in seen:
            seen[key] = value
    return merged


def _balanced_braces(text: str, start: int) -> str | None:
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


def recover_proposal(
    text: str,
    *,
    tool_ids: set[str],
    required_args: dict[str, list[str]] | None = None,
) -> dict[str, Any] | None:
    """Recover a normalized tool proposal from arbitrary model output.

    Returns ``{"tool_calls": [...], "text": ""}`` when at least one known tool
    call can be recovered, otherwise ``None``.  Never raises.
    """
    try:
        return _recover_proposal(text, tool_ids=tool_ids, required_args=required_args)
    except Exception:  # noqa: BLE001 - recovery must never break the turn
        return None


def _recover_proposal(
    text: object,
    *,
    tool_ids: object,
    required_args: dict[str, list[str]] | None,
) -> dict[str, Any] | None:
    if not isinstance(text, str) or not text.strip():
        return None
    ids = _clean_tool_ids(tool_ids)
    if not ids:
        return None
    required = _clean_required_args(required_args)
    for obj in _iter_json_objects(text):
        proposal = _normalize_json_object(obj, ids, required)
        if proposal is not None:
            return proposal
    calls = _recover_pseudo_calls(text, ids, required)
    if not calls:
        return None
    return {
        "tool_calls": [{"tool_id": call.tool_id, "arguments": call.arguments} for call in calls],
        "text": "",
    }


def _clean_tool_ids(tool_ids: object) -> set[str]:
    if not isinstance(tool_ids, (set, frozenset, list, tuple)):
        return set()
    return {item for item in tool_ids if isinstance(item, str) and item}


def _clean_required_args(
    required_args: dict[str, list[str]] | None,
) -> dict[str, list[str]]:
    if not isinstance(required_args, dict):
        return {}
    cleaned: dict[str, list[str]] = {}
    for key, value in required_args.items():
        if isinstance(key, str) and isinstance(value, (list, tuple)):
            cleaned[key] = [str(name) for name in value]
    return cleaned


def _canonical_tool_id(candidate: object, tool_ids: set[str]) -> str | None:
    if not isinstance(candidate, str):
        return None
    stripped = candidate.strip()
    if not stripped:
        return None
    if stripped in tool_ids:
        return stripped
    lowered = stripped.lower()
    matches = [tool_id for tool_id in tool_ids if tool_id.lower() == lowered]
    if len(matches) == 1:
        return matches[0]
    return None


# ── JSON proposal normalization ──────────────────────────────────────────────


def _normalize_json_object(
    obj: dict[str, Any],
    tool_ids: set[str],
    required_args: dict[str, list[str]],
) -> dict[str, Any] | None:
    raw_calls: list[Any] = []
    for key in ("tool_calls", "tool_call"):
        value = obj.get(key)
        if isinstance(value, list):
            raw_calls.extend(value)
            break
        if isinstance(value, dict):
            raw_calls.append(value)
            break
    if not raw_calls:
        if isinstance(obj.get("function_call"), dict):
            raw_calls.append(obj["function_call"])
        elif any(key in obj for key in (*_TOOL_ID_KEYS, "function")):
            raw_calls.append(obj)
    if not raw_calls and isinstance(obj.get("tool_calls"), str):
        raw_calls.append(obj["tool_calls"])
    calls: list[dict[str, Any]] = []
    for raw_call in raw_calls:
        call = _normalize_call_item(raw_call, tool_ids, required_args)
        if call is not None:
            calls.append(call)
    if not calls:
        return None
    return {"tool_calls": calls, "text": ""}


def _normalize_call_item(  # noqa: PLR0912
    item: Any,
    tool_ids: set[str],
    required_args: dict[str, list[str]],
) -> dict[str, Any] | None:
    if isinstance(item, str):
        tool_id = _canonical_tool_id(item, tool_ids)
        if tool_id is None:
            return None
        return {"tool_id": tool_id, "arguments": {}}
    if not isinstance(item, dict):
        return None
    function = item.get("function")
    function_dict = cast("dict[str, Any]", function) if isinstance(function, dict) else None
    # Pick the first key whose value actually resolves to a known tool id so
    # an inline argument (for example ``"name": "Excel"`` next to an
    # ``"action": "open_application"``) cannot shadow the tool id.
    tool_id = _canonical_from_keys(item, _TOOL_ID_KEYS, tool_ids)
    if tool_id is None:
        tool_id = _canonical_from_keys(function_dict, _TOOL_ID_KEYS, tool_ids)
    if tool_id is None and isinstance(function, str):
        tool_id = _canonical_tool_id(function, tool_ids)
    if tool_id is None:
        return None

    found_arguments = False
    raw_arguments: Any = None
    for source in (item, function_dict):
        if source is None:
            continue
        for key in _ARGUMENT_KEYS:
            if key in source:
                raw_arguments = source[key]
                found_arguments = True
                break
        if found_arguments:
            break
    if found_arguments:
        arguments = _normalize_arguments(raw_arguments, tool_id, required_args)
    else:
        arguments = _inline_arguments(item, function_dict, tool_id, required_args)
    if arguments is None:
        return None
    return {"tool_id": tool_id, "arguments": arguments}


def _canonical_from_keys(
    source: dict[str, Any] | None,
    keys: tuple[str, ...],
    tool_ids: set[str],
) -> str | None:
    if source is None:
        return None
    for key in keys:
        value = source.get(key)
        if not isinstance(value, str):
            continue
        tool_id = _canonical_tool_id(value, tool_ids)
        if tool_id is not None:
            return tool_id
    return None


def _matches_tool_id(value: Any, tool_id: str) -> bool:
    return isinstance(value, str) and value.strip().lower() == tool_id.lower()


def _inline_arguments(
    item: dict[str, Any],
    function_dict: dict[str, Any] | None,
    tool_id: str,
    required_args: dict[str, list[str]],
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    if function_dict is not None:
        merged.update(function_dict)
    merged.update(item)
    if tool_id == "act":
        script = merged.get("script")
        if isinstance(script, str):
            return {"script": script}
    required_names = set(required_args.get(tool_id, []))
    candidates: list[tuple[str, Any]] = []
    for key, value in merged.items():
        if key in _ARGUMENT_KEYS or key in _INLINE_METADATA_KEYS:
            continue
        # Exclude only the key(s) that actually named the tool; ``action`` and
        # ``name`` remain valid argument keys for other tools.
        if key in _TOOL_ID_KEYS and _matches_tool_id(value, tool_id):
            continue
        candidates.append((str(key), value))
    arguments: dict[str, Any] = {key: value for key, value in candidates if key != "text"}
    for key, value in candidates:
        if key != "text":
            continue
        optional = _OPTIONAL_ARG_KEYS.get(tool_id)
        if (
            "text" in required_names
            or (optional is not None and "text" in optional)
            or (
                optional is None
                and (
                    not arguments
                    or any(
                        other_key == "action" and not _matches_tool_id(other_value, tool_id)
                        for other_key, other_value in candidates
                    )
                )
            )
        ):
            arguments["text"] = value
    return arguments


def _argument_names(tool_id: str, required_args: dict[str, list[str]]) -> list[str]:
    names = required_args.get(tool_id, [])
    if names:
        return names
    fallback = _PRIMARY_ARG_FALLBACKS.get(tool_id)
    return [fallback] if fallback is not None else []


def _normalize_arguments(  # noqa: PLR0911, PLR0912
    raw: Any,
    tool_id: str,
    required_args: dict[str, list[str]],
) -> dict[str, Any] | None:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return _finalize_arguments({str(key): value for key, value in raw.items()}, tool_id)
    if isinstance(raw, list):
        if tool_id == "act":
            lines = [part.strip() for part in raw if isinstance(part, str) and part.strip()]
            return {"script": "\n".join(lines)} if lines else None
        return None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return {}
        embedded = extract_json_object(stripped)
        if embedded is not None:
            return _finalize_arguments(
                {str(key): value for key, value in embedded.items()}, tool_id
            )
        parsed: Any = None
        try:
            parsed = json.loads(stripped)
        except Exception:  # noqa: BLE001 - not JSON; try tolerant parsing
            parsed = None
        if isinstance(parsed, dict):
            return _finalize_arguments({str(key): value for key, value in parsed.items()}, tool_id)
        if isinstance(parsed, str):
            if tool_id == "act":
                return {"script": parsed}
            names = _argument_names(tool_id, required_args)
            if len(names) == 1:
                return {names[0]: parsed}
            if tool_id in _APP_LAUNCH_TOOL_IDS:
                return {"name": parsed}
            return None
        if tool_id == "act":
            return {"script": raw}
        from_text = _arguments_from_tokens(
            _scan_args(stripped), tool_id, required_args, allow_empty=False
        )
        if from_text is not None:
            return from_text
        names = _argument_names(tool_id, required_args)
        if len(names) == 1:
            return {names[0]: stripped}
        if tool_id in _APP_LAUNCH_TOOL_IDS:
            return {"name": stripped}
        return None
    return None


def _finalize_arguments(args: dict[str, Any], tool_id: str) -> dict[str, Any]:
    if len(args) == 1 and isinstance(args.get("args"), dict):
        inner = cast("dict[str, Any]", args["args"])
        return {str(key): value for key, value in inner.items()}
    if tool_id == "act" and "script" not in args and len(args) == 1:
        sole = next(iter(args.values()))
        if isinstance(sole, str):
            return {"script": sole}
    return args


# ── Pseudo-text recovery ─────────────────────────────────────────────────────


def _recover_pseudo_calls(
    text: str,
    tool_ids: set[str],
    required_args: dict[str, list[str]],
) -> list[_PseudoCall]:
    calls: list[_PseudoCall] = []
    for raw_line in text.splitlines():
        line = _clean_pseudo_line(raw_line)
        if not line:
            continue
        call = _parse_pseudo_line(line, tool_ids, required_args)
        if call is not None:
            calls.append(call)
    return calls


def _clean_pseudo_line(raw_line: str) -> str:
    line = raw_line.strip()
    if not line:
        return ""
    if line.startswith(("```", "~~~")):
        return ""
    bullet = _BULLET.match(line)
    if bullet is not None:
        line = line[bullet.end() :].strip()
    if line.startswith("`") and not line.startswith("```"):
        end = line.find("`", 1)
        if end > 1:
            inner = line[1:end].strip()
            remainder = line[end + 1 :].strip()
            if inner:
                line = f"{inner} {remainder}".strip() if remainder else inner
    for _ in range(2):
        prefix = _CALL_PREFIX.match(line)
        if prefix is None:
            break
        remainder_line = line[prefix.end() :].strip()
        if not remainder_line:
            break
        line = remainder_line
    return line.strip()


def _parse_pseudo_line(  # noqa: PLR0911
    line: str,
    tool_ids: set[str],
    required_args: dict[str, list[str]],
) -> _PseudoCall | None:
    match = _IDENTIFIER.match(line)
    if match is None:
        return None
    candidate = match.group(1)
    tool_id = _canonical_tool_id(candidate, tool_ids)
    if tool_id is None:
        return None
    rest = line[match.end() :].lstrip()
    if rest.startswith(":"):
        rest = rest[1:].lstrip()
    if rest.startswith("("):
        inner = _read_wrapper(rest)
        rest = inner.strip()
    if not rest:
        if tool_id == "act":
            return None
        names = required_args.get(tool_id, [])
        if names:
            return None
        return _PseudoCall(tool_id, {})
    tokens = _scan_args(rest)
    if tool_id == "act":
        arguments = _act_arguments(tokens)
    else:
        arguments = _arguments_from_tokens(tokens, tool_id, required_args, allow_empty=True)
    if arguments is None:
        return None
    return _PseudoCall(tool_id, arguments)


def _act_arguments(  # noqa: PLR0911, PLR0912
    tokens: list[_ArgToken],
) -> dict[str, Any] | None:
    for token in tokens:
        if token.key == "script":
            return {"script": token.text}
    non_keyed = [token for token in tokens if token.key is None]
    if not non_keyed:
        return None
    if all(token.quoted for token in non_keyed):
        lines = [token.text.strip() for token in non_keyed if token.text.strip()]
        if not lines:
            return None
        return {"script": "\n".join(lines)}
    if not any(token.quoted for token in non_keyed):
        first_word = non_keyed[0].text.split()[0].lower() if non_keyed[0].text.split() else ""
        if first_word not in _ACT_VERBS:
            return None
        script = " ".join(token.text for token in non_keyed).strip()
        return {"script": script} if script else None
    lines = []
    prefix: list[str] = []
    for token in non_keyed:
        if token.quoted:
            if prefix:
                first = prefix[0].split()[0].lower() if prefix[0].split() else ""
                if first in _ACT_VERBS:
                    lines.append(" ".join(prefix) + " " + _quote_script_piece(token.text))
                elif token.text.strip():
                    lines.append(token.text.strip())
                prefix = []
            elif token.text.strip():
                lines.append(token.text.strip())
        else:
            prefix.append(token.text)
    if not lines:
        script = " ".join(token.text for token in non_keyed).strip()
        return {"script": script} if script else None
    return {"script": "\n".join(lines)}


def _quote_script_piece(piece: str) -> str:
    escaped = piece.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _arguments_from_tokens(  # noqa: PLR0911
    tokens: list[_ArgToken],
    tool_id: str,
    required_args: dict[str, list[str]],
    *,
    allow_empty: bool,
) -> dict[str, Any] | None:
    keyed = [token for token in tokens if token.key is not None]
    if keyed:
        pairs: dict[str, Any] = {token.key: token.text for token in keyed if token.key is not None}
        return _finalize_arguments(pairs, tool_id)
    unkeyed = [token for token in tokens if token.key is None]
    if not unkeyed:
        if allow_empty and not required_args.get(tool_id):
            return {}
        return None
    if tool_id == "editor_control":
        quoted = [token.text.strip() for token in unkeyed if token.quoted and token.text.strip()]
        if len(quoted) >= _EDITOR_POSITIONAL_MIN_TOKENS:
            target_key = _EDITOR_POSITIONAL_TARGET_KEYS.get(quoted[0].lower())
            if target_key is not None:
                return {"action": quoted[0], target_key: quoted[1]}
    positional = _positional_value(unkeyed)
    if positional is None:
        return None
    names = _argument_names(tool_id, required_args)
    if len(names) == 1:
        return {names[0]: positional}
    if tool_id in _APP_LAUNCH_TOOL_IDS:
        return {"name": positional}
    return None


def _positional_value(tokens: list[_ArgToken]) -> str | None:
    for token in tokens:
        if token.quoted:
            return token.text
    joined = " ".join(token.text for token in tokens).strip()
    return joined or None


def _read_wrapper(text: str) -> str:
    end = _matching_paren_end(text, 0)
    if end <= len(text) and end > 0 and text[end - 1 : end] == ")":
        return text[1 : end - 1]
    return text[1:end]


def _matching_paren_end(text: str, start: int) -> int:
    depth = 0
    quote: str | None = None
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index + 1
    return len(text)


def _scan_args(text: str) -> list[_ArgToken]:
    tokens: list[_ArgToken] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char.isspace() or char == ",":
            index += 1
            continue
        if char == "(":
            end = _matching_paren_end(text, index)
            index = end if end > index else index + 1
            continue
        if char in ("'", '"'):
            value, end = _read_quoted(text, index)
            tokens.append(_ArgToken(value, True))
            index = end if end > index else index + 1
            continue
        head = _KEY_VALUE_HEAD.match(text, index)
        if head is not None and not _is_scheme_colon(text, head.end(), head.group(2)):
            value_index = head.end()
            while value_index < length and text[value_index].isspace():
                value_index += 1
            if value_index < length and text[value_index] in ("'", '"'):
                value, end = _read_quoted(text, value_index)
                tokens.append(_ArgToken(value, True, key=head.group(1)))
                index = end if end > value_index else value_index + 1
                continue
            value_end = value_index
            while (
                value_end < length and not text[value_end].isspace() and text[value_end] not in ",)"
            ):
                value_end += 1
            if value_end > value_index:
                tokens.append(_ArgToken(text[value_index:value_end], False, key=head.group(1)))
                index = value_end
                continue
            index = head.end() if head.end() > index else index + 1
            continue
        start = index
        while index < length and not text[index].isspace() and text[index] not in ",)":
            index += 1
        if index == start:
            index += 1
            continue
        tokens.append(_ArgToken(text[start:index], False))
    return tokens


def _is_scheme_colon(text: str, head_end: int, separator: str) -> bool:
    if separator != ":":
        return False
    if head_end >= len(text):
        return False
    return text[head_end] in ("/", "\\")


def _read_quoted(text: str, start: int) -> tuple[str, int]:
    quote = text[start]
    out: list[str] = []
    index = start + 1
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\" and index + 1 < length:
            nxt = text[index + 1]
            if nxt in (quote, "\\"):
                out.append(nxt)
            elif nxt in ('"', "'"):
                out.append(nxt)
            else:
                out.append("\\")
                out.append(nxt)
            index += 2
            continue
        if char == quote:
            return "".join(out), index + 1
        out.append(char)
        index += 1
    return "".join(out), length
