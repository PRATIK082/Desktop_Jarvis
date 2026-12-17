"""Parser for the line-oriented desktop command-script grammar."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from typing import Any, NamedTuple, NoReturn

from jarvis.act.models import ActCommand, ParsedScript, ParseIssue

MAX_SCRIPT_LINES = 64
MAX_TYPE_TEXT_CHARS = 2000
MAX_WAIT_MS = 10000
MAX_ANNOTATION_TEXT_CHARS = 120
MAX_NOTE_CHARS = 1000
MAX_SAY_CHARS = 2000
MAX_DONE_CHARS = 2000
MAX_ANNOTATIONS_PER_SCRIPT = 6

ANNOTATION_VERBS: frozenset[str] = frozenset(
    {"point", "box", "highlight", "circle", "ellipse", "arrow", "step", "label"}
)

_INT_PATTERN = re.compile(r"[+-]?[0-9]+")
_FUNCTION_KEY_PATTERN = re.compile(r"f(?:[1-9]|1[0-9]|2[0-4])")
_REF_BODY_PATTERN = re.compile(r"[0-9]+")

_BUTTONS: frozenset[str] = frozenset({"left", "right", "middle"})

_KEY_ALIASES: dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "ctl": "ctrl",
    "shift": "shift",
    "alt": "alt",
    "option": "alt",
    "win": "win",
    "meta": "win",
    "cmd": "win",
    "command": "win",
    "super": "win",
    "escape": "esc",
    "return": "enter",
    "enter": "enter",
    "del": "delete",
    "ins": "insert",
}

_NAMED_KEYS: frozenset[str] = frozenset(
    {
        "enter",
        "tab",
        "esc",
        "space",
        "backspace",
        "delete",
        "insert",
        "home",
        "end",
        "pageup",
        "page_up",
        "pagedown",
        "page_down",
        "up",
        "down",
        "left",
        "right",
        "arrowup",
        "arrowdown",
        "arrowleft",
        "arrowright",
        "capslock",
        "caps_lock",
        "numlock",
        "num_lock",
        "scrolllock",
        "scroll_lock",
        "printscreen",
        "print_screen",
        "pause",
        "menu",
        "apps",
        "volumeup",
        "volumedown",
        "volumemute",
        "medianext",
        "mediaprev",
        "mediaplay",
        "mediastop",
        "play",
        "stop",
        "nexttrack",
        "previoustrack",
        "sleep",
        "wakeup",
        "browserback",
        "browserforward",
        "browserrefresh",
        "browsersearch",
        "browserhome",
        "browserstop",
        "minus",
        "equals",
        "comma",
        "period",
        "slash",
        "backslash",
        "semicolon",
        "quote",
        "grave",
        "leftbracket",
        "rightbracket",
        "bracketleft",
        "bracketright",
    }
)


class _Token(NamedTuple):
    text: str
    quoted: bool


class _ParseError(Exception):
    """Internal signal used to abort parsing of a single line."""


def _fail(message: str) -> NoReturn:
    raise _ParseError(message)


def _tokenize(line: str) -> list[_Token]:
    tokens: list[_Token] = []
    current: list[str] = []
    in_token = False
    saw_quote = False
    index = 0
    length = len(line)
    while index < length:
        char = line[index]
        if char.isspace():
            if in_token:
                tokens.append(_Token("".join(current), saw_quote))
                current = []
                in_token = False
                saw_quote = False
            index += 1
            continue
        if char == '"':
            in_token = True
            saw_quote = True
            index += 1
            closed = False
            while index < length:
                inner = line[index]
                if inner == "\\" and index + 1 < length:
                    escaped = line[index + 1]
                    if escaped in {'"', "\\"}:
                        current.append(escaped)
                        index += 2
                        continue
                    current.append(inner)
                    index += 1
                    continue
                if inner == '"':
                    closed = True
                    index += 1
                    break
                current.append(inner)
                index += 1
            if not closed:
                _fail("Unterminated quoted string.")
            continue
        current.append(char)
        in_token = True
        index += 1
    if in_token:
        tokens.append(_Token("".join(current), saw_quote))
    return tokens


def _is_reference(token: _Token) -> bool:
    return not token.quoted and token.text.startswith("#")


def _parse_element(token: _Token) -> int:
    body = token.text[1:]
    if not token.text.startswith("#") or not _REF_BODY_PATTERN.fullmatch(body):
        _fail(f"Element reference must look like #N, got {token.text!r}.")
    number = int(body)
    if number < 1:
        _fail("Element references start at #1.")
    return number


def _parse_float(token: _Token, name: str) -> float:
    text = token.text.strip()
    if not text or "_" in text:
        _fail(f"{name} must be a finite number, got {token.text!r}.")
    try:
        value = float(text)
    except ValueError:
        _fail(f"{name} must be a finite number, got {token.text!r}.")
    if not math.isfinite(value):
        _fail(f"{name} must be a finite number, got {token.text!r}.")
    return value


def _parse_int(
    token: _Token,
    name: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    text = token.text.strip()
    if not _INT_PATTERN.fullmatch(text):
        _fail(f"{name} must be an integer, got {token.text!r}.")
    value = int(text)
    if minimum is not None and value < minimum:
        _fail(f"{name} must be at least {minimum}, got {value}.")
    if maximum is not None and value > maximum:
        _fail(f"{name} must be at most {maximum}, got {value}.")
    return value


def _require_count(tokens: list[_Token], expected: int, usage: str) -> None:
    if len(tokens) != expected:
        _fail(f"Wrong number of arguments. Usage: {usage}")


def _require_min_count(tokens: list[_Token], minimum: int, usage: str) -> None:
    if len(tokens) < minimum:
        _fail(f"Wrong number of arguments. Usage: {usage}")


def _require_max_count(tokens: list[_Token], maximum: int, usage: str) -> None:
    if len(tokens) > maximum:
        _fail(f"Wrong number of arguments. Usage: {usage}")


def _bounded_text(token: _Token, label: str, limit: int) -> str:
    text = token.text
    if len(text) > limit:
        _fail(f"{label} must be at most {limit} characters, got {len(text)}.")
    return text


def _normalize_key(raw: str) -> str:
    cleaned = raw.strip().lower()
    if not cleaned:
        _fail("Key name cannot be empty.")
    alias = _KEY_ALIASES.get(cleaned)
    if alias is not None:
        return alias
    if cleaned in _NAMED_KEYS:
        return cleaned
    if len(cleaned) == 1 and cleaned.isprintable():
        return cleaned
    if _FUNCTION_KEY_PATTERN.fullmatch(cleaned):
        return cleaned
    _fail(f"Unknown key: {raw!r}.")
    return cleaned


def _parse_combo(raw: str) -> list[str]:
    if not raw or any(char.isspace() for char in raw):
        _fail(f"Malformed key combination: {raw!r}.")
    keys: list[str] = []
    for part in raw.split("+"):
        if not part:
            _fail(f"Malformed key combination: {raw!r}.")
        keys.append(_normalize_key(part))
    return keys


def _handle_move(tokens: list[_Token]) -> dict[str, Any]:
    usage = "move x y"
    _require_count(tokens, 2, usage)
    return {"x": _parse_float(tokens[0], "x"), "y": _parse_float(tokens[1], "y")}


def _click_options(tokens: list[_Token]) -> tuple[str, int]:
    button = "left"
    count = 1
    seen_button = False
    seen_count = False
    for token in tokens:
        lowered = token.text.lower()
        if lowered in _BUTTONS:
            if seen_button:
                _fail("Click button was specified more than once.")
            button = lowered
            seen_button = True
        elif lowered.startswith("x") and len(lowered) > 1:
            if seen_count:
                _fail("Click count was specified more than once.")
            count = _parse_int(_Token(lowered[1:], token.quoted), "click count", minimum=1)
            seen_count = True
        else:
            _fail(
                "Unexpected click option: "
                f"{token.text!r}. Usage: click x y [left|right|middle] [xN]"
            )
    return button, count


def _handle_click(tokens: list[_Token]) -> dict[str, Any]:
    usage = "click x y [left|right|middle] [xN] or click #N [left|right|middle] [xN]"
    if tokens and _is_reference(tokens[0]):
        element = _parse_element(tokens[0])
        button, count = _click_options(tokens[1:])
        return {"element": element, "button": button, "count": count}
    _require_min_count(tokens, 2, usage)
    x = _parse_float(tokens[0], "x")
    y = _parse_float(tokens[1], "y")
    button, count = _click_options(tokens[2:])
    return {"x": x, "y": y, "button": button, "count": count}


def _handle_double(tokens: list[_Token]) -> dict[str, Any]:
    usage = "double x y or double #N"
    if len(tokens) == 1:
        if not _is_reference(tokens[0]):
            _fail(f"Wrong number of arguments. Usage: {usage}")
        return {"element": _parse_element(tokens[0])}
    _require_count(tokens, 2, usage)
    return {"x": _parse_float(tokens[0], "x"), "y": _parse_float(tokens[1], "y")}


def _handle_drag(tokens: list[_Token]) -> dict[str, Any]:
    _require_count(tokens, 4, "drag x1 y1 x2 y2")
    return {
        "x1": _parse_float(tokens[0], "x1"),
        "y1": _parse_float(tokens[1], "y1"),
        "x2": _parse_float(tokens[2], "x2"),
        "y2": _parse_float(tokens[3], "y2"),
    }


def _handle_scroll(tokens: list[_Token]) -> dict[str, Any]:
    _require_count(tokens, 4, "scroll x y dx dy")
    return {
        "x": _parse_float(tokens[0], "x"),
        "y": _parse_float(tokens[1], "y"),
        "dx": _parse_float(tokens[2], "dx"),
        "dy": _parse_float(tokens[3], "dy"),
    }


def _handle_type(tokens: list[_Token]) -> dict[str, Any]:
    if tokens and _is_reference(tokens[0]):
        _require_count(tokens, 2, 'type #N "text"')
        element = _parse_element(tokens[0])
        text = _bounded_text(tokens[1], "type text", MAX_TYPE_TEXT_CHARS)
        return {"element": element, "text": text}
    _require_count(tokens, 1, 'type "text"')
    text = _bounded_text(tokens[0], "type text", MAX_TYPE_TEXT_CHARS)
    return {"text": text}


def _handle_press(tokens: list[_Token]) -> dict[str, Any]:
    usage = "press KEY[+KEY...] or press #N"
    if len(tokens) == 1 and _is_reference(tokens[0]):
        return {"element": _parse_element(tokens[0])}
    _require_count(tokens, 1, usage)
    return {"keys": _parse_combo(tokens[0].text)}


def _parse_single_key(tokens: list[_Token], verb: str) -> dict[str, Any]:
    _require_count(tokens, 1, f"{verb} KEY")
    raw = tokens[0].text
    if "+" in raw:
        _fail(f"{verb} expects a single key, got {raw!r}.")
    return {"key": _normalize_key(raw)}


def _handle_hold(tokens: list[_Token]) -> dict[str, Any]:
    return _parse_single_key(tokens, "hold")


def _handle_release(tokens: list[_Token]) -> dict[str, Any]:
    return _parse_single_key(tokens, "release")


def _handle_wait(tokens: list[_Token]) -> dict[str, Any]:
    _require_count(tokens, 1, "wait ms")
    ms = _parse_int(tokens[0], "wait milliseconds", minimum=0, maximum=MAX_WAIT_MS)
    return {"ms": ms}


def _handle_rect(tokens: list[_Token], usage: str) -> dict[str, Any]:
    _require_min_count(tokens, 4, usage)
    return {
        "x": _parse_float(tokens[0], "x"),
        "y": _parse_float(tokens[1], "y"),
        "w": _parse_float(tokens[2], "w"),
        "h": _parse_float(tokens[3], "h"),
    }


def _handle_inspect(tokens: list[_Token]) -> dict[str, Any]:
    _require_count(tokens, 4, "inspect x y w h")
    return _handle_rect(tokens, "inspect x y w h")


def _handle_copy(tokens: list[_Token]) -> dict[str, Any]:
    _require_count(tokens, 4, "copy x y w h")
    return _handle_rect(tokens, "copy x y w h")


def _handle_find(tokens: list[_Token]) -> dict[str, Any]:
    _require_count(tokens, 1, 'find "text"')
    return {"query": tokens[0].text}


def _handle_open(tokens: list[_Token]) -> dict[str, Any]:
    _require_count(tokens, 1, 'open "target"')
    return {"target": tokens[0].text}


def _handle_focus(tokens: list[_Token]) -> dict[str, Any]:
    _require_count(tokens, 1, "focus #N")
    if not _is_reference(tokens[0]):
        _fail(f"focus expects an element reference like #3, got {tokens[0].text!r}.")
    return {"element": _parse_element(tokens[0])}


def _handle_say(tokens: list[_Token]) -> dict[str, Any]:
    _require_count(tokens, 1, 'say "text"')
    return {"text": _bounded_text(tokens[0], "say text", MAX_SAY_CHARS)}


def _handle_done(tokens: list[_Token]) -> dict[str, Any]:
    _require_count(tokens, 1, 'done "summary"')
    return {"text": _bounded_text(tokens[0], "done summary", MAX_DONE_CHARS)}


def _handle_note(tokens: list[_Token]) -> dict[str, Any]:
    _require_count(tokens, 1, 'note "text"')
    return {"text": _bounded_text(tokens[0], "note text", MAX_NOTE_CHARS)}


def _label_arg(tokens: list[_Token], offset: int, usage: str) -> str:
    extra = tokens[offset:]
    if not extra:
        return ""
    if len(extra) != 1:
        _fail(f"Wrong number of arguments. Usage: {usage}")
    return _bounded_text(extra[0], "annotation label", MAX_ANNOTATION_TEXT_CHARS)


def _handle_point(tokens: list[_Token]) -> dict[str, Any]:
    usage = 'point x y ["label"] or point #N ["label"]'
    if tokens and _is_reference(tokens[0]):
        _require_max_count(tokens, 2, usage)
        label = _label_arg(tokens, 1, usage)
        return {"kind": "point", "element": _parse_element(tokens[0]), "text": label}
    _require_min_count(tokens, 2, usage)
    x = _parse_float(tokens[0], "x")
    y = _parse_float(tokens[1], "y")
    label = _label_arg(tokens, 2, usage)
    return {"kind": "point", "x": x, "y": y, "text": label}


def _handle_box(tokens: list[_Token]) -> dict[str, Any]:
    usage = 'box x y w h ["label"]'
    _require_min_count(tokens, 4, usage)
    x = _parse_float(tokens[0], "x")
    y = _parse_float(tokens[1], "y")
    w = _parse_float(tokens[2], "w")
    h = _parse_float(tokens[3], "h")
    label = _label_arg(tokens, 4, usage)
    return {"kind": "box", "x": x, "y": y, "w": w, "h": h, "text": label}


def _handle_highlight(tokens: list[_Token]) -> dict[str, Any]:
    usage = 'highlight x y w h ["label"]'
    _require_min_count(tokens, 4, usage)
    x = _parse_float(tokens[0], "x")
    y = _parse_float(tokens[1], "y")
    w = _parse_float(tokens[2], "w")
    h = _parse_float(tokens[3], "h")
    label = _label_arg(tokens, 4, usage)
    return {"kind": "highlight", "x": x, "y": y, "w": w, "h": h, "text": label}


def _handle_circle(tokens: list[_Token]) -> dict[str, Any]:
    usage = 'circle x y r ["label"]'
    _require_min_count(tokens, 3, usage)
    x = _parse_float(tokens[0], "x")
    y = _parse_float(tokens[1], "y")
    r = _parse_float(tokens[2], "r")
    label = _label_arg(tokens, 3, usage)
    return {"kind": "circle", "x": x, "y": y, "r": r, "text": label}


def _handle_ellipse(tokens: list[_Token]) -> dict[str, Any]:
    usage = 'ellipse x y w h ["label"]'
    _require_min_count(tokens, 4, usage)
    x = _parse_float(tokens[0], "x")
    y = _parse_float(tokens[1], "y")
    w = _parse_float(tokens[2], "w")
    h = _parse_float(tokens[3], "h")
    label = _label_arg(tokens, 4, usage)
    return {"kind": "ellipse", "x": x, "y": y, "w": w, "h": h, "text": label}


def _handle_arrow(tokens: list[_Token]) -> dict[str, Any]:
    usage = 'arrow x1 y1 x2 y2 ["label"]'
    _require_min_count(tokens, 4, usage)
    x1 = _parse_float(tokens[0], "x1")
    y1 = _parse_float(tokens[1], "y1")
    x2 = _parse_float(tokens[2], "x2")
    y2 = _parse_float(tokens[3], "y2")
    label = _label_arg(tokens, 4, usage)
    return {"kind": "arrow", "x1": x1, "y1": y1, "x2": x2, "y2": y2, "text": label}


def _handle_step(tokens: list[_Token]) -> dict[str, Any]:
    usage = 'step x y "text" or step "text"'
    if len(tokens) == 1:
        text = _bounded_text(tokens[0], "step text", MAX_ANNOTATION_TEXT_CHARS)
        return {"kind": "step", "text": text}
    _require_count(tokens, 3, usage)
    x = _parse_float(tokens[0], "x")
    y = _parse_float(tokens[1], "y")
    text = _bounded_text(tokens[2], "step text", MAX_ANNOTATION_TEXT_CHARS)
    return {"kind": "step", "x": x, "y": y, "text": text}


def _handle_label(tokens: list[_Token]) -> dict[str, Any]:
    _require_count(tokens, 3, 'label x y "text"')
    x = _parse_float(tokens[0], "x")
    y = _parse_float(tokens[1], "y")
    text = _bounded_text(tokens[2], "label text", MAX_ANNOTATION_TEXT_CHARS)
    return {"kind": "label", "x": x, "y": y, "text": text}


def _handle_clear(tokens: list[_Token]) -> dict[str, Any]:
    _require_count(tokens, 0, "clear")
    return {"kind": "clear"}


def _handle_task(tokens: list[_Token]) -> dict[str, Any]:
    if not tokens:
        _fail('Usage: task add "title" | task done <n> | task activate <n> | task list')
    action = tokens[0].text.lower()
    rest = tokens[1:]
    if action == "add":
        if len(rest) != 1:
            _fail('Wrong number of arguments. Usage: task add "title"')
        title = rest[0].text
        if not title.strip():
            _fail("Task title cannot be empty.")
        return {"action": "add", "title": title}
    if action in {"done", "activate"}:
        if len(rest) != 1:
            _fail(f"Wrong number of arguments. Usage: task {action} <n>")
        index = _parse_int(rest[0], "task index", minimum=1)
        return {"action": action, "index": index}
    if action == "list":
        if rest:
            _fail("Wrong number of arguments. Usage: task list")
        return {"action": "list"}
    _fail(f"Unknown task action: {tokens[0].text!r}.")
    return {"action": "list"}


_VERB_HANDLERS: dict[str, Callable[[list[_Token]], dict[str, Any]]] = {
    "move": _handle_move,
    "click": _handle_click,
    "double": _handle_double,
    "drag": _handle_drag,
    "scroll": _handle_scroll,
    "type": _handle_type,
    "press": _handle_press,
    "hold": _handle_hold,
    "release": _handle_release,
    "wait": _handle_wait,
    "inspect": _handle_inspect,
    "copy": _handle_copy,
    "find": _handle_find,
    "open": _handle_open,
    "focus": _handle_focus,
    "say": _handle_say,
    "done": _handle_done,
    "note": _handle_note,
    "point": _handle_point,
    "box": _handle_box,
    "highlight": _handle_highlight,
    "circle": _handle_circle,
    "ellipse": _handle_ellipse,
    "arrow": _handle_arrow,
    "step": _handle_step,
    "label": _handle_label,
    "clear": _handle_clear,
    "task": _handle_task,
}


def _parse_verb(verb_token: _Token, tokens: list[_Token]) -> tuple[str, dict[str, Any]]:
    if verb_token.quoted:
        _fail(f"Unknown verb: {verb_token.text!r}.")
    verb = verb_token.text.lower()
    handler = _VERB_HANDLERS.get(verb)
    if handler is None:
        _fail(f"Unknown verb: {verb_token.text!r}.")
    return verb, handler(tokens)


def parse_command(line: str, line_no: int = 1) -> ActCommand | ParseIssue:
    """Parse a single command line into an ActCommand or a ParseIssue."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return ParseIssue(line=line_no, raw=line, error="Empty or comment-only line.")
    try:
        tokens = _tokenize(line)
        if not tokens:
            _fail("Empty command line.")
        verb, args = _parse_verb(tokens[0], tokens[1:])
    except _ParseError as exc:
        return ParseIssue(line=line_no, raw=line, error=str(exc))
    return ActCommand(line=line_no, verb=verb, raw=line, args=args)


def parse_script(text: str) -> ParsedScript:
    """Parse script text, collecting valid commands and per-line issues."""
    commands: list[ActCommand] = []
    issues: list[ParseIssue] = []
    annotation_count = 0
    for line_no, raw in enumerate(text.splitlines(), start=1):
        if line_no > MAX_SCRIPT_LINES:
            issues.append(
                ParseIssue(
                    line=line_no,
                    raw=raw,
                    error=f"Script exceeds the maximum of {MAX_SCRIPT_LINES} lines.",
                )
            )
            continue
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parsed = parse_command(raw, line_no)
        if isinstance(parsed, ParseIssue):
            issues.append(parsed)
            continue
        if parsed.verb in ANNOTATION_VERBS:
            annotation_count += 1
            if annotation_count > MAX_ANNOTATIONS_PER_SCRIPT:
                message = (
                    "Too many annotation commands: a script may draw at most "
                    f"{MAX_ANNOTATIONS_PER_SCRIPT} annotations."
                )
                issues.append(ParseIssue(line=line_no, raw=raw, error=message))
                continue
        commands.append(parsed)
    return ParsedScript(commands=commands, issues=issues)
