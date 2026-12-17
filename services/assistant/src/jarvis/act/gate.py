"""Safety gate for desktop action commands.

Rules are intentionally small and deterministic: an allow verdict means the
command may run without an extra prompt, confirm means the user should approve
it first, and deny means the command must never run.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any, Literal

from jarvis.act.models import ActCommand, GateDecision

_SENSITIVE_LONG_KEYWORDS: tuple[str, ...] = (
    "password",
    "passwd",
    "passcode",
    "passphrase",
    "secret",
    "token",
    "secure",
    "api key",
    "apikey",
)
_SENSITIVE_SHORT_PATTERN = re.compile(r"(?<![a-z])(?:pin|cvv|otp)(?![a-z])")
_SENSITIVE_META_KEYS: tuple[str, ...] = (
    "name",
    "role",
    "automation_id",
    "label",
    "placeholder",
    "autocomplete",
)
_SENSITIVE_FLAG_KEYS: tuple[str, ...] = (
    "sensitive",
    "password",
    "is_password",
    "is_sensitive",
)

_CAMEL_LOWER_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_CAMEL_UPPER_BOUNDARY = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])")
_NON_ALNUM = re.compile(r"[^A-Za-z0-9]+")
# Strip ASCII controls, Unicode whitespace/zero-width marks and BOM before
# checking a target scheme so "java\u200bscript:" cannot hide from the gate.
_TARGET_NOISE = re.compile(
    r"[\x00-\x20\x7f-\x9f\u00a0\u1680\u2000-\u200f\u2028-\u202f"
    r"\u205f-\u2064\u3000\ufeff]+"
)
_FOCUS_KEYS: tuple[str, ...] = ("focused", "is_focused", "has_focus")

_KEY_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "ctl": "ctrl",
    "meta": "win",
    "cmd": "win",
    "command": "win",
    "super": "win",
    "windows": "win",
    "escape": "esc",
    "option": "alt",
    "return": "enter",
    "del": "delete",
    "ins": "insert",
}

_ConfirmRisk = Literal["medium", "high"]
_DANGEROUS_COMBOS: dict[frozenset[str], tuple[_ConfirmRisk, str]] = {
    frozenset({"alt", "f4"}): (
        "high",
        "Closing the active window with Alt+F4 needs confirmation.",
    ),
    frozenset({"win", "l"}): (
        "high",
        "Locking the workstation with Win+L needs confirmation.",
    ),
    frozenset({"win", "r"}): (
        "medium",
        "Opening the Run dialog with Win+R needs confirmation.",
    ),
    frozenset({"ctrl", "shift", "esc"}): (
        "high",
        "Opening Task Manager with Ctrl+Shift+Esc needs confirmation.",
    ),
    frozenset({"win", "x"}): (
        "medium",
        "Opening the system quick-link menu with Win+X needs confirmation.",
    ),
}

_DENIED_COMBO = frozenset({"ctrl", "alt", "delete"})
_MODIFIER_TOKENS = frozenset({"ctrl", "alt", "shift", "win"})
_SENSITIVE_VERBS = frozenset({"type", "inspect", "copy"})
_CLICK_VERBS = frozenset({"click", "double"})
_UNSAFE_SCHEMES = ("javascript:", "data:", "vbscript:", "file:", "shell:")


def _normalize_key_token(token: str) -> str:
    cleaned = token.strip().lower()
    return _KEY_ALIASES.get(cleaned, cleaned)


def _key_tokens(keys: Any) -> list[str]:
    """Flatten a key list (or single combo string) into normalized tokens."""
    raw_parts: list[str] = []
    if isinstance(keys, str):
        raw_parts.append(keys)
    elif isinstance(keys, (list, tuple)):
        raw_parts.extend(entry for entry in keys if isinstance(entry, str))
    tokens: list[str] = []
    for part in raw_parts:
        for piece in part.split("+"):
            normalized = _normalize_key_token(piece)
            if normalized:
                tokens.append(normalized)
    return tokens


def _clean_target(target: str) -> str:
    return _TARGET_NOISE.sub("", target).lower()


def _iter_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                yield key
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _iter_strings(item)


def _normalize_sensitive_text(value: str) -> str:
    spaced = _CAMEL_LOWER_BOUNDARY.sub(" ", value)
    spaced = _CAMEL_UPPER_BOUNDARY.sub(" ", spaced)
    return _NON_ALNUM.sub(" ", spaced).lower()


class SafetyGate:
    """Classify action commands as allow, confirm, or deny."""

    def __init__(self, *, confirm_enabled: bool = True) -> None:
        self.confirm_enabled = bool(confirm_enabled)

    def evaluate(self, command: ActCommand, context: dict[str, Any] | None = None) -> GateDecision:
        ctx: dict[str, Any] = context or {}
        verb = command.verb.strip().lower()
        args = command.args if isinstance(command.args, dict) else {}

        denied = self._deny(verb, args, ctx)
        if denied is not None:
            return denied

        confirmation = self._confirm(verb, args, ctx)
        if confirmation is not None:
            if not self.confirm_enabled:
                return GateDecision(
                    verdict="allow",
                    risk="low",
                    reason=(
                        "Confirmation prompts are disabled; allowing this command "
                        f"without asking ({confirmation.reason})"
                    ),
                    category=confirmation.category,
                )
            return confirmation

        return GateDecision(
            verdict="allow",
            risk="low",
            reason="No safety rule requires confirmation for this command.",
            category="action",
        )

    def is_sensitive_field(self, field_name: str, meta: dict[str, Any] | None = None) -> bool:
        candidates: list[str] = [field_name] if isinstance(field_name, str) else []
        if meta:
            candidates.extend(_iter_strings(meta))
        for candidate in candidates:
            normalized = _normalize_sensitive_text(candidate)
            if not normalized:
                continue
            if any(keyword in normalized for keyword in _SENSITIVE_LONG_KEYWORDS):
                return True
            if _SENSITIVE_SHORT_PATTERN.search(normalized):
                return True
        return False

    def is_sensitive_element(self, element: Any) -> bool:
        """True when an accessibility element looks like a password/secret field."""
        if not isinstance(element, dict):
            return False
        if any(bool(element.get(flag)) for flag in _SENSITIVE_FLAG_KEYS):
            return True
        name = element.get("name")
        meta = {
            key: element[key]
            for key in _SENSITIVE_META_KEYS
            if key in element and element[key] is not None
        }
        return self.is_sensitive_field(name if isinstance(name, str) else "", meta)

    @staticmethod
    def is_focused_element(element: Any) -> bool:
        """True when element metadata marks it as the focused control."""
        if not isinstance(element, dict):
            return False
        return any(bool(element.get(key)) for key in _FOCUS_KEYS)

    def _deny(self, verb: str, args: dict[str, Any], ctx: dict[str, Any]) -> GateDecision | None:  # noqa: PLR0911
        if verb == "open":
            target = args.get("target")
            if isinstance(target, str):
                cleaned = _clean_target(target)
                for scheme in _UNSAFE_SCHEMES:
                    if cleaned.startswith(scheme):
                        return GateDecision(
                            verdict="deny",
                            risk="high",
                            reason=f"Opening {scheme} targets is not allowed.",
                            category="unsafe_open",
                        )

        if verb in {"press", "hold"}:
            keys = args.get("keys") if verb == "press" else args.get("key", args.get("keys"))
            held = _key_tokens(ctx.get("held_keys", []))
            tokens = _key_tokens(keys)
            effective = [*held, *tokens]
            if _DENIED_COMBO.issubset(frozenset(effective)):
                return GateDecision(
                    verdict="deny",
                    risk="high",
                    reason="The Ctrl+Alt+Delete secure attention sequence is not allowed.",
                    category="denied_shortcut",
                )
            if verb == "press":
                return None
            if any(
                combo.issubset(frozenset(effective)) for combo in _DANGEROUS_COMBOS
            ):
                return GateDecision(
                    verdict="deny",
                    risk="high",
                    reason=(
                        "Combining held keys into a dangerous shortcut is not allowed."
                    ),
                    category="held_shortcut",
                )
            return None

        if verb in _SENSITIVE_VERBS and bool(ctx.get("sensitive_field")):
            return GateDecision(
                verdict="deny",
                risk="high",
                reason=f"Refusing to {verb} while a sensitive field is focused.",
                category="sensitive_field",
            )

        return None

    def _confirm(self, verb: str, args: dict[str, Any], ctx: dict[str, Any]) -> GateDecision | None:  # noqa: PLR0911
        if verb in {"press", "hold"}:
            keys = args.get("keys") if verb == "press" else args.get("key", args.get("keys"))
            tokens = _key_tokens(keys)
            held = _key_tokens(ctx.get("held_keys", []))
            effective = [*held, *tokens]
            enter_press = (
                verb == "press"
                and "enter" in tokens
                and tokens.count("enter") == 1
                and all(
                    piece in _MODIFIER_TOKENS or piece == "enter" for piece in tokens
                )
            )
            if enter_press:
                compose_like = bool(ctx.get("compose_like"))
                last_typed = bool(ctx.get("last_typed"))
                danger_target = bool(ctx.get("danger_target"))
                explicit_modifiers = any(token in _MODIFIER_TOKENS for token in tokens)
                # Modifiers supplied in the same press combo stay allowed (an
                # explicit shortcut), but a key held from an earlier command
                # must not silently bypass the risky-Enter confirmation.
                if (compose_like or last_typed or danger_target) and (
                    not explicit_modifiers or held
                ):
                    return GateDecision(
                        verdict="confirm",
                        risk="medium",
                        reason=("Pressing Enter could submit or confirm a consequential action."),
                        category="risky_enter",
                    )

            # Duplicate modifiers ("alt+alt+f4", "win+meta+l") collapse in the
            # keyboard backend, so match on the key set rather than token count.
            effective_set = frozenset(effective)
            for combo, (risk, reason) in _DANGEROUS_COMBOS.items():
                if not combo.issubset(effective_set):
                    continue
                if not combo.issubset(frozenset(tokens)):
                    # _deny already blocks held-key combinations; keep this guard
                    # for direct SafetyGate callers.
                    return GateDecision(
                        verdict="deny",
                        risk="high",
                        reason=(
                            "Combining held keys into a dangerous shortcut is not allowed."
                        ),
                        category="held_shortcut",
                    )
                return GateDecision(
                    verdict="confirm",
                    risk=risk,
                    reason=reason,
                    category="dangerous_shortcut",
                )

        if verb in _CLICK_VERBS and bool(ctx.get("danger_target")):
            return GateDecision(
                verdict="confirm",
                risk="high" if verb == "double" else "medium",
                reason=(
                    "Clicking a dangerous target (such as a delete control) needs confirmation."
                ),
                category="dangerous_click",
            )

        return None
