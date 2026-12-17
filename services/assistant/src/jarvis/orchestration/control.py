"""Deterministic parsing of desktop-control voice/text commands.

Recognizes four control intents without stealing ordinary commands:
mode switches, pending-confirmation approve/cancel replies, and status queries.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

__all__ = ["ControlIntent", "parse_control_intent"]

_MAX_PENDING_DETAIL = 80
_ELLIPSIS = "..."


@dataclass(frozen=True)
class ControlIntent:
    kind: str  # "mode" | "confirm" | "cancel" | "status"
    mode: str | None = None
    response: str = ""


_MODE_NAMES: dict[str, str] = {
    "drive": "drive",
    "background": "background",
    "guide": "guide",
    "dry_run": "dry-run",
}

_APOSTROPHES = str.maketrans({"\u2019": "'", "\u2018": "'", "`": "'"})
_DO_NOT_RE = re.compile(r"\bdo\s+not\b")
_DONT_RE = re.compile(r"\bdont\b")
_WHATS_RE = re.compile(r"\bwhats\b")
_WORD_RE = re.compile(r"[a-z0-9']+")

_DRIVE_PHRASES = frozenset(
    {
        "drive",
        "drive mode",
        "full",
        "full mode",
        "full control",
        "full control mode",
        "control",
        "control mode",
        "take control",
        "take over",
        "take over control",
        "pull control",
        "pull control mode",
        "give me control",
        "give me full control",
        "let me drive",
        "let me take control",
        "manual control",
        "manual control mode",
        "resume control",
        "exit guide",
        "exit guide mode",
        "stop guide mode",
        "turn off guide mode",
        "disable guide mode",
        "leave guide mode",
    }
)

_BACKGROUND_PHRASES = frozenset(
    {
        "background",
        "background mode",
        "run in background",
        "run in the background",
        "work in background",
        "work in the background",
        "quiet",
        "quiet mode",
        "go quiet",
        "be quiet",
        "stay quiet",
        "quiet down",
        "silent",
        "silent mode",
    }
)

_GUIDE_PHRASES = frozenset(
    {
        "guide",
        "guide mode",
        "guide me",
        "guide me mode",
        "guide me through it",
        "show me",
        "show me mode",
        "point me",
        "point me mode",
        "point me to it",
        "walk me through",
        "walk me through it",
    }
)

_DRY_RUN_PHRASES = frozenset(
    {
        "dry run",
        "dry run mode",
        "plan only",
        "plan only mode",
        "safe mode",
        "don't touch",
        "don't touch mode",
        "don't touch anything",
        "don't touch my pc",
        "don't touch my computer",
        "don't touch the pc",
        "don't touch the computer",
        "simulate",
        "simulation mode",
        "preview only",
    }
)

_PREFIX_VERBS = (
    "switch back to",
    "go back to",
    "return to",
    "back to",
    "switch to",
    "switch",
    "change mode to",
    "change to",
    "set mode to",
    "set to",
    "go into",
    "go to",
    "enter",
    "activate",
    "enable",
    "turn on",
    "put me in",
    "put us in",
    "use",
    "move to",
)


def _expand_mode_phrases(phrases: frozenset[str]) -> frozenset[str]:
    expanded: set[str] = set(phrases)
    for phrase in phrases:
        for verb in _PREFIX_VERBS:
            expanded.add(f"{verb} {phrase}")
    return frozenset(expanded)


_MODE_PHRASES: dict[str, frozenset[str]] = {
    "drive": _expand_mode_phrases(_DRIVE_PHRASES),
    "background": _expand_mode_phrases(_BACKGROUND_PHRASES),
    "guide": _expand_mode_phrases(_GUIDE_PHRASES),
    "dry_run": _expand_mode_phrases(_DRY_RUN_PHRASES),
}

_CONFIRM_PHRASES = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "yup",
        "sure",
        "approve",
        "approved",
        "confirm",
        "confirmed",
        "go ahead",
        "do it",
        "proceed",
        "allow",
        "ok",
        "okay",
        "alright",
        "affirmative",
        "go for it",
        "do that",
        "run it",
        "confirm it",
        "approve it",
        "allow it",
        "yes do it",
        "yes go ahead",
        "yes proceed",
        "yes confirm",
        "yes approve",
        "yeah go ahead",
        "yeah do it",
        "yep go ahead",
        "sure do it",
        "please do",
        "go ahead and do it",
        "go on",
        "continue",
    }
)

_CANCEL_PHRASES = frozenset(
    {
        "no",
        "nope",
        "nah",
        "negative",
        "cancel",
        "cancel it",
        "cancel that",
        "stop",
        "stop it",
        "stop that",
        "deny",
        "denied",
        "reject",
        "rejected",
        "abort",
        "abort it",
        "don't",
        "don't do it",
        "don't touch",
        "don't touch it",
        "don't touch that",
        "don't touch anything",
        "don't run it",
        "don't run that",
        "don't proceed",
        "no thanks",
        "no thank you",
        "not now",
        "never mind",
        "nevermind",
        "disallow",
        "decline",
        "skip",
        "skip it",
    }
)

_STATUS_PHRASES = frozenset(
    {
        "what mode",
        "which mode",
        "current mode",
        "control status",
        "act status",
        "mode status",
        "what mode are we in",
        "what mode am i in",
        "what mode are you in",
        "which mode are we in",
        "which mode am i in",
        "which mode are you in",
        "what is the current mode",
        "what's the current mode",
        "what is the mode",
        "what's the mode",
        "what is my current mode",
        "what's my current mode",
        "tell me the current mode",
        "tell me what mode you are in",
        "tell me which mode you are in",
    }
)

_LEADING_FILLERS = frozenset(
    {"please", "pls", "kindly", "hey", "hi", "hello", "ok", "okay", "alright"}
)
_LEADING_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("hey", "jarvis"),
    ("ok", "jarvis"),
    ("okay", "jarvis"),
    ("hi", "jarvis"),
    ("hello", "jarvis"),
    ("jarvis",),
)
_COMMAND_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("can", "you"),
    ("could", "you"),
    ("would", "you"),
    ("will", "you"),
    ("can", "we"),
    ("could", "we"),
    ("let's",),
    ("lets",),
    ("let", "us"),
    ("i", "want", "to"),
    ("i'd", "like", "to"),
    ("i", "would", "like", "to"),
)
_TRAILING_FILLERS = frozenset({"please", "pls", "kindly", "jarvis", "thanks", "thank"})
_THANK_YOU = ("thank", "you")


def _tokenize(user_input: str) -> list[str]:
    text = user_input.translate(_APOSTROPHES).lower()
    text = _DO_NOT_RE.sub("don't", text)
    text = _DONT_RE.sub("don't", text)
    text = _WHATS_RE.sub("what's", text)
    tokens: list[str] = []
    for raw in _WORD_RE.findall(text):
        token = raw.strip("'")
        if token:
            tokens.append(token)
    return tokens


def _strip_prefix(tokens: list[str], prefix: tuple[str, ...]) -> list[str] | None:
    if len(tokens) > len(prefix) and tuple(tokens[: len(prefix)]) == prefix:
        return tokens[len(prefix) :]
    return None


def _strip_wrappers(tokens: list[str]) -> list[str]:
    current = tokens
    changed = True
    while changed and current:
        changed = False
        if len(current) > 1 and current[0] in _LEADING_FILLERS:
            current = current[1:]
            changed = True
            continue
        for prefix in (*_LEADING_PREFIXES, *_COMMAND_PREFIXES):
            stripped = _strip_prefix(current, prefix)
            if stripped is not None:
                current = stripped
                changed = True
                break
        if changed:
            continue
        if len(current) > 1 and current[-1] in _TRAILING_FILLERS:
            current = current[:-1]
            changed = True
            continue
        if len(current) > len(_THANK_YOU) and tuple(current[-len(_THANK_YOU) :]) == _THANK_YOU:
            current = current[: -len(_THANK_YOU)]
            changed = True
    return current


def _pending_detail(pending: dict[str, Any]) -> str:
    for key in (
        "summary",
        "description",
        "command_raw",
        "command",
        "action",
        "tool_id",
        "id",
    ):
        value = pending.get(key)
        if isinstance(value, str) and value.strip():
            text = " ".join(value.split())
            if len(text) > _MAX_PENDING_DETAIL:
                limit = _MAX_PENDING_DETAIL - len(_ELLIPSIS)
                return text[:limit].rstrip() + _ELLIPSIS
            return text
    return "awaiting confirmation"


def _mode_name(mode: str) -> str:
    return _MODE_NAMES.get(mode, mode or "unknown")


def _status_response(current_mode: str, pending: dict[str, Any] | None) -> str:
    name = _mode_name(current_mode)
    if pending is None:
        return f"Current mode: {name}. No pending confirmation."
    detail = _pending_detail(pending)
    return (
        f"Current mode: {name}. Pending confirmation: {detail}. Say yes to approve or no to cancel."
    )


def _mode_response(target_mode: str, current_mode: str) -> str:
    name = _mode_name(target_mode)
    if current_mode == target_mode:
        return f"Already in {name} mode."
    return f"Switched to {name} mode."


def _pending_reply(phrase: str) -> ControlIntent | None:
    if phrase in _CONFIRM_PHRASES:
        return ControlIntent(kind="confirm", response="Approved.")
    if phrase in _CANCEL_PHRASES:
        return ControlIntent(kind="cancel", response="Cancelled.")
    return None


def _mode_intent(phrase: str, current_mode: str) -> ControlIntent | None:
    for target_mode, phrases in _MODE_PHRASES.items():
        if phrase in phrases:
            return ControlIntent(
                kind="mode",
                mode=target_mode,
                response=_mode_response(target_mode, current_mode),
            )
    return None


def parse_control_intent(
    user_input: str,
    *,
    pending: dict[str, Any] | None = None,
    current_mode: str = "drive",
) -> ControlIntent | None:
    """Parse a mode switch, pending confirmation reply, or status query.

    Returns ``None`` when the utterance should be handled as an ordinary
    command or conversation (for example ``"open C drive"``).
    """
    if not isinstance(user_input, str):
        return None
    tokens = _strip_wrappers(_tokenize(user_input))
    if not tokens:
        return None
    phrase = " ".join(tokens)
    normalized_current = current_mode.strip().lower()

    if phrase in _STATUS_PHRASES:
        return ControlIntent(
            kind="status",
            response=_status_response(normalized_current, pending),
        )

    if pending is not None:
        reply = _pending_reply(phrase)
        if reply is not None:
            return reply

    return _mode_intent(phrase, normalized_current)
