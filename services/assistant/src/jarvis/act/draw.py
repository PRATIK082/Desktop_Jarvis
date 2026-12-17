"""Annotation list management for guide and dry-run overlays."""

from __future__ import annotations

import re
from typing import Any

from jarvis.act.models import ActCommand, Annotation

MAX_ANNOTATIONS = 6
MAX_TEXT_LENGTH = 120

ANNOTATION_KINDS: frozenset[str] = frozenset(
    {"point", "box", "highlight", "circle", "ellipse", "arrow", "step", "label", "clear"}
)
_APPENDABLE_KINDS: frozenset[str] = ANNOTATION_KINDS - {"clear"}

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_WHITESPACE_RUN = re.compile(r"\s+")

_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passwd|passcode|secret|token|api[\s_-]?key|pin|cvv|otp)\b"
    r"\s*[:=]\s*\S+"
)
_BEARER_TOKEN = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/\s:@]+):[^/\s@]+@")


def _sanitize_text(text: Any) -> str:
    if text is None:
        return ""
    raw = text if isinstance(text, str) else str(text)
    cleaned = _CONTROL_CHARS.sub(" ", raw)
    cleaned = _WHITESPACE_RUN.sub(" ", cleaned).strip()
    cleaned = _SECRET_ASSIGNMENT.sub(lambda match: f"{match.group(1)}: [redacted]", cleaned)
    cleaned = _BEARER_TOKEN.sub(lambda match: f"{match.group(1)} [redacted]", cleaned)
    cleaned = _URL_CREDENTIALS.sub(lambda match: f"{match.group(1)}:[redacted]@", cleaned)
    if len(cleaned) > MAX_TEXT_LENGTH:
        cleaned = cleaned[:MAX_TEXT_LENGTH].rstrip()
    return cleaned


def _coord(args: dict[str, Any], key: str) -> float | None:
    value = args.get(key)
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


class DrawList:
    """Bounded list of annotations with clear semantics."""

    def __init__(self, max_items: int = MAX_ANNOTATIONS) -> None:
        self.max_items = max(0, int(max_items))
        self._items: list[Annotation] = []

    @property
    def items(self) -> list[Annotation]:
        return self._items

    def apply(self, command: ActCommand) -> Annotation:
        verb = command.verb.strip().lower()
        args: dict[str, Any] = command.args if isinstance(command.args, dict) else {}

        if verb == "clear":
            self._items.clear()
            return Annotation(kind="clear")

        requested_kind = args.get("kind")
        kind = requested_kind.strip().lower() if isinstance(requested_kind, str) else verb
        if kind == "clear":
            self._items.clear()
            return Annotation(kind="clear")
        if kind not in _APPENDABLE_KINDS:
            message = f"Unsupported annotation command: {command.verb!r}."
            raise ValueError(message)

        if len(self._items) >= self.max_items:
            message = f"Annotation limit reached ({self.max_items})."
            raise ValueError(message)

        text_raw = args.get("text", "")
        color_raw = args.get("color", "accent")
        x_value = _coord(args, "x")
        y_value = _coord(args, "y")
        if kind == "arrow":
            # Parsed arrow args use x1/y1 for the tail; the annotation model
            # stores the start point in x/y and the head in x2/y2.
            x_value = _coord(args, "x1") if x_value is None else x_value
            y_value = _coord(args, "y1") if y_value is None else y_value
        annotation = Annotation(
            kind=kind,
            x=x_value,
            y=y_value,
            w=_coord(args, "w"),
            h=_coord(args, "h"),
            x2=_coord(args, "x2"),
            y2=_coord(args, "y2"),
            r=_coord(args, "r"),
            text=_sanitize_text(text_raw),
            color=color_raw if isinstance(color_raw, str) and color_raw else "accent",
        )
        self._items.append(annotation)
        return annotation
