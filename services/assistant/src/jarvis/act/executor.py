"""Execution engine for desktop command scripts."""

from __future__ import annotations

import importlib
import re
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Protocol

from jarvis.act.coords import CoordinateMapper
from jarvis.act.draw import DrawList
from jarvis.act.gate import SafetyGate
from jarvis.act.grammar import parse_script
from jarvis.act.models import (
    ActCommand,
    ActMode,
    ActRunResult,
    Annotation,
    CommandOutcome,
    GateDecision,
    ParseIssue,
    PendingConfirmation,
)


class ActionBackend(Protocol):
    """Operating-system actions used by the executor."""

    def move_pointer(self, x: int, y: int) -> str: ...

    def click(self, x: int, y: int, button: str = "left", count: int = 1) -> str: ...

    def double_click(self, x: int, y: int) -> str: ...

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> str: ...

    def scroll(self, x: int, y: int, dx: int, dy: int) -> str: ...

    def type_text(self, text: str) -> str: ...

    def press_keys(self, keys: list[str]) -> str: ...

    def hold_key(self, key: str) -> str: ...

    def release_key(self, key: str) -> str: ...

    def inspect(self, x: int, y: int, w: int, h: int) -> dict[str, Any]: ...

    def copy_region(self, x: int, y: int, w: int, h: int) -> dict[str, Any]: ...

    def open_target(self, target: str) -> str: ...

    def focus_element(self, element: dict[str, Any]) -> str: ...

    def click_element(
        self, element: dict[str, Any], button: str = "left", count: int = 1
    ) -> str: ...

    def type_into_element(self, element: dict[str, Any], text: str) -> str: ...

    def list_elements(self) -> list[dict[str, Any]]: ...

    def front_app(self) -> str | None: ...


@dataclass
class ActContext:
    """Per-run inputs that influence safety and target resolution."""

    mode: ActMode = "drive"
    elements: list[dict[str, Any]] = field(default_factory=list)
    screen_bounds: dict[str, float] | None = None
    front_app: str | None = None
    compose_like: bool = False
    sensitive_field: bool = False
    confirm_enabled: bool = True
    danger_target: bool = False


ANNOTATION_VERBS: frozenset[str] = frozenset(
    {"point", "box", "highlight", "circle", "ellipse", "arrow", "step", "label", "clear"}
)
META_VERBS: frozenset[str] = frozenset({"say", "done", "note", "task"})
POINTER_VERBS: frozenset[str] = frozenset({"move", "drag", "scroll"})

_GUIDE_SKIPPED = "Guide mode annotates only; no action was taken."
_BACKGROUND_BLOCKED = (
    "Pointer-coordinate actions are blocked in background mode. "
    "Switch to Drive mode or use element references (#N) instead."
)
_PAIR_LEN = 2
_RECT_LEN = 4
_FIND_RESULT_LEN = 2

_SENSITIVE_VERBS: frozenset[str] = frozenset({"type", "inspect", "copy"})
_DANGEROUS_TARGET_FIELDS: tuple[str, ...] = (
    "name",
    "label",
    "text",
    "value",
    "role",
    "automation_id",
    "automationId",
    "title",
    "description",
    "tooltip",
    "placeholder",
)
_DANGEROUS_TARGET_PHRASES: tuple[str, ...] = (
    "delete",
    "remove",
    "erase",
    "wipe",
    "trash",
    "discard",
    "send",
    "submit",
    "confirm",
    "approve",
    "accept",
    "pay",
    "payment",
    "purchase",
    "buy",
    "checkout",
    "place order",
    "buy now",
    "close",
    "shut down",
    "shutdown",
    "power off",
    "restart",
    "reboot",
    "uninstall",
    "factory reset",
    "reset",
    "format",
    "log out",
    "logout",
    "sign out",
    "signout",
    "deactivate",
    "proceed",
    "continue",
)
_COMPOSER_APP_PHRASES: tuple[str, ...] = (
    "gmail",
    "outlook",
    "thunderbird",
    "mail",
    "email",
    "slack",
    "discord",
    "teams",
    "whatsapp",
    "telegram",
    "messenger",
    "chat",
    "compose",
    "message",
    "signal",
    "wechat",
    "twitter",
    "facebook",
    "instagram",
    "linkedin",
    "reddit",
    "bluesky",
    "mastodon",
)
_COMPOSER_ELEMENT_FIELDS: tuple[str, ...] = (
    "name",
    "label",
    "placeholder",
    "automation_id",
    "automationId",
    "value",
    "role",
)
_COMPOSER_ELEMENT_PHRASES: tuple[str, ...] = (
    "compose",
    "message",
    "reply",
    "chat",
    "email",
    "mail",
    "subject",
    "comment",
    "tweet",
    "post",
    "write a",
    "type a",
    "send a",
)
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_LABEL_SPLIT = re.compile(r"[^a-z0-9]+")


@dataclass(slots=True)
class _InvokeResult:
    ok: bool
    value: Any
    detail: str
    duration_ms: float


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _text(args: dict[str, Any], *names: str) -> str:
    for name in names:
        value = args.get(name)
        if isinstance(value, str):
            return value
        if value is not None and not isinstance(value, (dict, list)):
            return str(value)
    return ""


def _mapper_for(context: ActContext) -> CoordinateMapper:
    bounds = context.screen_bounds
    capture_width: Any = None
    capture_height: Any = None
    if isinstance(bounds, dict):
        capture_width = bounds.get("capture_width", bounds.get("source_width"))
        capture_height = bounds.get("capture_height", bounds.get("source_height"))
    return CoordinateMapper(
        capture_width=_as_float(capture_width),
        capture_height=_as_float(capture_height),
        screen_bounds=bounds,
    )


def _element_center(  # noqa: PLR0911, PLR0912
    element: dict[str, Any], index: int
) -> tuple[float, float]:
    center = element.get("center")
    if isinstance(center, dict):
        cx = _as_float(center.get("x"))
        cy = _as_float(center.get("y"))
        if cx is not None and cy is not None:
            return (cx, cy)
    elif isinstance(center, (list, tuple)) and len(center) >= _PAIR_LEN:
        cx = _as_float(center[0])
        cy = _as_float(center[1])
        if cx is not None and cy is not None:
            return (cx, cy)

    for bounds_key in ("bounds", "rect"):
        box = element.get(bounds_key)
        if isinstance(box, dict):
            left = _as_float(box.get("left", box.get("x")))
            top = _as_float(box.get("top", box.get("y")))
            width = _as_float(box.get("width", box.get("w")))
            height = _as_float(box.get("height", box.get("h")))
            if left is not None and top is not None and width is not None and height is not None:
                return (left + width / 2.0, top + height / 2.0)
        elif isinstance(box, (list, tuple)) and len(box) >= _RECT_LEN:
            left = _as_float(box[0])
            top = _as_float(box[1])
            width = _as_float(box[2])
            height = _as_float(box[3])
            if left is not None and top is not None and width is not None and height is not None:
                return (left + width / 2.0, top + height / 2.0)
        elif isinstance(box, str):
            parts = [part.strip() for part in box.split(",")]
            if len(parts) >= _RECT_LEN:
                try:
                    left, top, width, height = (
                        float(part) for part in parts[:_RECT_LEN]
                    )
                except ValueError:
                    continue
                return (left + width / 2.0, top + height / 2.0)

    x = _as_float(element.get("x", element.get("left")))
    y = _as_float(element.get("y", element.get("top")))
    w = _as_float(element.get("w", element.get("width")))
    h = _as_float(element.get("h", element.get("height")))
    if x is not None and y is not None:
        if w is not None and h is not None and w > 0 and h > 0:
            return (x + w / 2.0, y + h / 2.0)
        return (x, y)
    message = f"Element #{index} has no on-screen position."
    raise ValueError(message)


def _planned_message(command: ActCommand, args: dict[str, Any]) -> str:  # noqa: PLR0911, PLR0912
    verb = command.verb
    if verb == "move":
        return f"Would move the pointer to ({args.get('x')}, {args.get('y')})."
    if verb in {"click", "double"}:
        action = "click" if verb == "click" else "double-click"
        if "element" in args:
            return f"Would {action} element #{args.get('element')}."
        return f"Would {action} at ({args.get('x')}, {args.get('y')})."
    if verb == "drag":
        return (
            f"Would drag from ({args.get('x1')}, {args.get('y1')}) "
            f"to ({args.get('x2')}, {args.get('y2')})."
        )
    if verb == "scroll":
        return (
            f"Would scroll at ({args.get('x')}, {args.get('y')}) "
            f"by ({args.get('dx')}, {args.get('dy')})."
        )
    if verb == "type":
        if "element" in args:
            return f"Would type into element #{args.get('element')}."
        return "Would type text."
    if verb == "press":
        if "element" in args and not args.get("keys"):
            return f"Would focus element #{args.get('element')}."
        keys = args.get("keys") or []
        combo = "+".join(str(key) for key in keys) if isinstance(keys, list) else str(keys)
        return f"Would press {combo or 'keys'}."
    if verb == "hold":
        return f"Would hold key {args.get('key', '')}.".replace(" .", ".")
    if verb == "release":
        return f"Would release key {args.get('key', '')}.".replace(" .", ".")
    if verb == "wait":
        return f"Would wait {args.get('ms', 0)} ms."
    if verb == "inspect":
        return (
            f"Would inspect the region at ({args.get('x')}, {args.get('y')}) "
            f"size {args.get('w')}x{args.get('h')}."
        )
    if verb == "copy":
        return (
            f"Would copy the region at ({args.get('x')}, {args.get('y')}) "
            f"size {args.get('w')}x{args.get('h')}."
        )
    if verb == "find":
        return f"Would search the current elements for {args.get('query', '')!r}."
    if verb == "open":
        return f"Would open {args.get('target', '')}."
    if verb == "focus":
        return f"Would focus element #{args.get('element')}."
    return f"Would run {command.verb}."


def _is_pointer_coordinate(command: ActCommand) -> bool:
    args = command.args if isinstance(command.args, dict) else {}
    if command.verb in POINTER_VERBS:
        return True
    return command.verb in {"click", "double"} and "element" not in args


def _single_key(args: dict[str, Any]) -> str:
    key = args.get("key")
    if isinstance(key, str) and key.strip():
        return key.strip()
    keys = args.get("keys")
    if isinstance(keys, list):
        for item in keys:
            if isinstance(item, str) and item.strip():
                return item.strip()
    if isinstance(keys, str) and keys.strip():
        return keys.strip()
    return ""


def _normalize_label(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    spaced = _CAMEL_BOUNDARY.sub(" ", value)
    return " ".join(part for part in _LABEL_SPLIT.split(spaced.lower()) if part)


def _contains_phrase(normalized: str, phrases: tuple[str, ...]) -> bool:
    if not normalized:
        return False
    padded = f" {normalized} "
    return any(f" {phrase} " in padded for phrase in phrases)


def _element_texts(
    element: dict[str, Any], fields: tuple[str, ...]
) -> list[str]:
    texts: list[str] = []
    for key in fields:
        value = element.get(key)
        if isinstance(value, str):
            normalized = _normalize_label(value)
            if normalized:
                texts.append(normalized)
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, str):
                    normalized = _normalize_label(item)
                    if normalized:
                        texts.append(normalized)
    return texts


def _element_is_dangerous(element: dict[str, Any] | None) -> bool:
    if not isinstance(element, dict):
        return False
    return any(
        _contains_phrase(text, _DANGEROUS_TARGET_PHRASES)
        for text in _element_texts(element, _DANGEROUS_TARGET_FIELDS)
    )


def _front_app_is_composer(front_app: str | None) -> bool:
    if not isinstance(front_app, str):
        return False
    return _contains_phrase(
        _normalize_label(front_app), _COMPOSER_APP_PHRASES
    )


def _press_includes_enter(args: dict[str, Any]) -> bool:
    keys_raw = args.get("keys")
    tokens: list[str] = []
    if isinstance(keys_raw, list):
        tokens = [str(item).strip().lower() for item in keys_raw]
    elif isinstance(keys_raw, str):
        tokens = [part.strip().lower() for part in keys_raw.split("+")]
    return any(token in {"enter", "return"} for token in tokens)


def _gate_context(
    context: ActContext,
    confirmed: bool,
    *,
    sensitive: bool = False,
    held_keys: set[str] | None = None,
    last_typed: bool = False,
    danger_target: bool = False,
    compose_like: bool = False,
) -> dict[str, Any]:
    return {
        "front_app": context.front_app,
        "mode": context.mode,
        "confirmed": bool(confirmed),
        "compose_like": bool(context.compose_like or compose_like),
        "sensitive_field": bool(context.sensitive_field or sensitive),
        "danger_target": bool(context.danger_target or danger_target),
        "last_typed": bool(last_typed),
        "held_keys": sorted(held_keys) if held_keys else [],
    }


def _gate_data(decision: GateDecision) -> dict[str, Any]:
    return {
        "gate": decision.to_dict(),
        "verdict": decision.verdict,
        "risk": decision.risk,
        "reason": decision.reason,
        "category": decision.category,
    }


def _ok_for(outcomes: list[CommandOutcome], pending: PendingConfirmation | None) -> bool:
    del pending  # awaiting_confirmation is not a failure; earlier failures still count
    return not any(outcome.status in {"failed", "blocked"} for outcome in outcomes)


class ActExecutor:
    """Parse and run a script against an ActionBackend under the safety gate."""

    def __init__(
        self,
        backend: ActionBackend,
        *,
        gate: SafetyGate | None = None,
        clocks: Any | None = None,
        confirm_ttl_s: float = 30.0,
    ) -> None:
        self.backend = backend
        self.gate = gate if gate is not None else SafetyGate()
        self.clocks = clocks
        self.confirm_ttl_s = float(confirm_ttl_s)

    def execute_script(  # noqa: PLR0912, PLR0915
        self,
        script: str,
        *,
        context: ActContext | None = None,
        confirmed: bool = False,
        confirm_line: int | None = None,
    ) -> ActRunResult:
        ctx = context if context is not None else ActContext()
        started_at = datetime.now(UTC).isoformat()
        started = time.perf_counter()
        parsed = parse_script(script)
        ctx = self._prepare_context(ctx, parsed.commands)
        mapper = _mapper_for(ctx)
        draw = DrawList()

        outcomes: list[CommandOutcome] = []
        spoken: list[str] = []
        notes: list[str] = []
        done_text: str | None = None
        pending: PendingConfirmation | None = None
        app_response_ms = 0.0
        focused_sensitive = any(
            self.gate.is_focused_element(element)
            and self.gate.is_sensitive_element(element)
            for element in ctx.elements
        )
        inferred_compose_like = (
            ctx.compose_like
            or _front_app_is_composer(ctx.front_app)
            or self._elements_suggest_composer(ctx.elements)
        )
        held_keys: set[str] = set()
        last_typed = False

        items: list[ParseIssue | ActCommand] = [*parsed.issues, *parsed.commands]
        items.sort(key=lambda item: (item.line, 1 if isinstance(item, ActCommand) else 0))

        stopped = False
        index = 0
        try:
            while index < len(items):
                item = items[index]
                index += 1

                if isinstance(item, ParseIssue):
                    outcomes.append(
                        CommandOutcome(
                            line=item.line,
                            raw=item.raw,
                            verb="parse",
                            status="failed",
                            message=item.error,
                            data={"error": item.error},
                        )
                    )
                    continue

                command = item
                args = command.args if isinstance(command.args, dict) else {}
                verb = command.verb

                if verb in META_VERBS:
                    outcome, done_text = self._handle_meta(
                        command, args, spoken, notes, done_text
                    )
                    outcomes.append(outcome)
                    continue

                if verb in ANNOTATION_VERBS or (verb == "point" and "element" in args):
                    annotation_outcome, stop_here = self._handle_annotation(
                        command, args, ctx, draw
                    )
                    outcomes.append(annotation_outcome)
                    if stop_here:
                        stopped = True
                        break
                    continue

                if ctx.mode == "guide":
                    outcomes.append(
                        CommandOutcome(
                            line=command.line,
                            raw=command.raw,
                            verb=verb,
                            status="skipped",
                            message=_GUIDE_SKIPPED,
                            data={"mode": "guide"},
                        )
                    )
                    continue

                element: dict[str, Any] | None = None
                if "element" in args:
                    element, error_message = self._resolve_element(
                        args.get("element"), ctx.elements
                    )
                    if error_message is not None:
                        outcomes.append(
                            CommandOutcome(
                                line=command.line,
                                raw=command.raw,
                                verb=verb,
                                status="failed",
                                message=error_message,
                                data={
                                    "reason": "element_not_found",
                                    "element": args.get("element"),
                                },
                            )
                        )
                        stopped = True
                        break

                line_confirmed = confirmed or (
                    confirm_line is not None and command.line == confirm_line
                )
                element_sensitive = focused_sensitive or (
                    element is not None and self.gate.is_sensitive_element(element)
                )
                element_dangerous = (
                    element is not None
                    and verb in {"click", "double"}
                    and _element_is_dangerous(element)
                )
                decision = self.gate.evaluate(
                    command,
                    _gate_context(
                        ctx,
                        line_confirmed,
                        sensitive=element_sensitive,
                        held_keys=held_keys,
                        last_typed=last_typed,
                        danger_target=element_dangerous,
                        compose_like=inferred_compose_like,
                    ),
                )
                if decision.verdict == "confirm" and not ctx.confirm_enabled:
                    decision = GateDecision(
                        verdict="allow",
                        risk="low",
                        reason=(
                            "Confirmation prompts are disabled; allowing this command "
                            f"without asking ({decision.reason})"
                        ),
                        category=decision.category,
                    )

                if decision.verdict == "deny":
                    outcomes.append(
                        CommandOutcome(
                            line=command.line,
                            raw=command.raw,
                            verb=verb,
                            status="blocked",
                            message=f"Blocked by safety gate: {decision.reason}",
                            data=_gate_data(decision),
                        )
                    )
                    stopped = True
                    break

                if ctx.mode == "dry_run":
                    message = _planned_message(command, args)
                    data: dict[str, Any] = {}
                    if decision.verdict == "confirm":
                        message = (
                            f"{message} This command would require confirmation: "
                            f"{decision.reason}"
                        )
                        data = {
                            "requires_confirmation": True,
                            "risk": decision.risk,
                            "reason": decision.reason,
                        }
                    outcomes.append(
                        CommandOutcome(
                            line=command.line,
                            raw=command.raw,
                            verb=verb,
                            status="planned",
                            message=message,
                            data=data,
                        )
                    )
                    continue

                if ctx.mode == "background" and _is_pointer_coordinate(command):
                    outcomes.append(
                        CommandOutcome(
                            line=command.line,
                            raw=command.raw,
                            verb=verb,
                            status="blocked",
                            message=_BACKGROUND_BLOCKED,
                            data={"reason": "background_pointer_block", "mode": "background"},
                        )
                    )
                    continue

                if decision.verdict == "confirm" and not line_confirmed:
                    ttl = float(self.confirm_ttl_s)
                    pending = PendingConfirmation(
                        id=uuid.uuid4().hex,
                        command_line=command.line,
                        command_raw=command.raw,
                        reason=decision.reason,
                        expires_at=time.time() + ttl,
                        ttl_s=ttl,
                    )
                    outcomes.append(
                        CommandOutcome(
                            line=command.line,
                            raw=command.raw,
                            verb=verb,
                            status="awaiting_confirmation",
                            message=f"Confirmation required: {decision.reason}",
                            data=_gate_data(decision),
                        )
                    )
                    break

                outcome, call_ms = self._run_action(command, args, ctx, mapper, element)
                app_response_ms += call_ms
                outcomes.append(outcome)
                if outcome.status == "done":
                    if verb == "hold":
                        key = _single_key(args).strip().lower()
                        if key:
                            held_keys.add(key)
                    elif verb == "release":
                        held_keys.discard(_single_key(args).strip().lower())
                    elif verb == "type":
                        if _text(args, "text").strip():
                            last_typed = True
                    elif verb == "press" and _press_includes_enter(args):
                        last_typed = False
                if outcome.status == "failed":
                    stopped = True
                    break
        finally:
            if held_keys:
                # Never leave a key stuck down after a stop, cancel, pending pause
                # or any unexpected failure.
                for key in sorted(held_keys):
                    with suppress(Exception):
                        self.backend.release_key(key)

        if stopped:
            for item in items[index:]:
                if isinstance(item, ParseIssue):
                    outcomes.append(
                        CommandOutcome(
                            line=item.line,
                            raw=item.raw,
                            verb="parse",
                            status="failed",
                            message=item.error,
                            data={"error": item.error},
                        )
                    )
                else:
                    outcomes.append(
                        CommandOutcome(
                            line=item.line,
                            raw=item.raw,
                            verb=item.verb,
                            status="skipped",
                            message="Skipped because an earlier command did not complete.",
                            data={"reason": "stopped"},
                        )
                    )

        dispatch_ms = (time.perf_counter() - started) * 1000.0
        finished_at = datetime.now(UTC).isoformat()
        telemetry: dict[str, Any] = {
            "started_at": started_at,
            "finished_at": finished_at,
            "dispatch_ms": dispatch_ms,
            "app_response_ms": app_response_ms,
            "commands": len(parsed.commands),
            "lines": len(script.splitlines()),
        }
        if self.clocks is not None:
            with suppress(Exception):
                self.clocks.record(
                    observation_ms=0.0,
                    transport_ms=0.0,
                    inference_ms=0.0,
                    dispatch_ms=dispatch_ms,
                    app_response_ms=app_response_ms,
                    feedback_ms=0.0,
                    turn_id=None,
                    mode=ctx.mode,
                    detail={"commands": len(parsed.commands), "outcomes": len(outcomes)},
                )

        return ActRunResult(
            ok=_ok_for(outcomes, pending),
            mode=ctx.mode,
            outcomes=outcomes,
            annotations=list(draw.items),
            pending=pending,
            spoken=spoken,
            notes=notes,
            done=done_text,
            telemetry=telemetry,
        )

    def _prepare_context(
        self, ctx: ActContext, commands: list[ActCommand]
    ) -> ActContext:
        elements = list(ctx.elements)
        front_app = ctx.front_app
        has_sensitive = any(command.verb in _SENSITIVE_VERBS for command in commands)
        has_enter = any(
            command.verb == "press" and _press_includes_enter(command.args)
            for command in commands
        )
        if has_enter and not front_app:
            try:
                detected = self.backend.front_app()
            except Exception:  # noqa: BLE001 - context lookup is best effort
                detected = None
            if isinstance(detected, str) and detected.strip():
                front_app = detected.strip()
        need_elements = has_sensitive or (
            has_enter and not _front_app_is_composer(front_app)
        )
        if need_elements and not elements:
            try:
                fetched = self.backend.list_elements()
            except Exception:  # noqa: BLE001 - context lookup is best effort
                fetched = None
            if isinstance(fetched, list):
                elements = [dict(item) for item in fetched if isinstance(item, dict)]
        if elements == ctx.elements and front_app == ctx.front_app:
            return ctx
        return replace(ctx, elements=elements, front_app=front_app)

    def _elements_suggest_composer(self, elements: list[dict[str, Any]]) -> bool:
        for element in elements:
            if not isinstance(element, dict):
                continue
            if not self.gate.is_focused_element(element):
                continue
            if any(
                _contains_phrase(text, _COMPOSER_ELEMENT_PHRASES)
                for text in _element_texts(element, _COMPOSER_ELEMENT_FIELDS)
            ):
                return True
        return False

    def _handle_meta(
        self,
        command: ActCommand,
        args: dict[str, Any],
        spoken: list[str],
        notes: list[str],
        done_text: str | None,
    ) -> tuple[CommandOutcome, str | None]:
        verb = command.verb
        if verb == "say":
            text = _text(args, "text")
            spoken.append(text)
            return (
                CommandOutcome(
                    line=command.line,
                    raw=command.raw,
                    verb=verb,
                    status="done",
                    message=f"Say: {text}",
                    data={"text": text},
                ),
                done_text,
            )
        if verb == "done":
            summary = _text(args, "summary", "text")
            done_text = summary
            return (
                CommandOutcome(
                    line=command.line,
                    raw=command.raw,
                    verb=verb,
                    status="done",
                    message=f"Done: {summary}" if summary else "Done.",
                    data={"text": summary},
                ),
                done_text,
            )
        if verb == "note":
            text = _text(args, "text")
            notes.append(text)
            return (
                CommandOutcome(
                    line=command.line,
                    raw=command.raw,
                    verb=verb,
                    status="done",
                    message="Note added.",
                    data={"text": text},
                ),
                done_text,
            )
        data = dict(args)
        action = str(data.get("action", "list"))
        if "n" in data and "index" not in data:
            data["index"] = data.get("n")
        return (
            CommandOutcome(
                line=command.line,
                raw=command.raw,
                verb="task",
                status="done",
                message=f"Task {action}.",
                data=data,
            ),
            done_text,
        )

    def _handle_annotation(
        self,
        command: ActCommand,
        args: dict[str, Any],
        ctx: ActContext,
        draw: DrawList,
    ) -> tuple[CommandOutcome, bool]:
        verb = command.verb
        draw_command = command
        kind = args.get("kind") if isinstance(args.get("kind"), str) else verb
        if "element" in args and kind == "point":
            element, error_message = self._resolve_element(args.get("element"), ctx.elements)
            if error_message is not None:
                return (
                    CommandOutcome(
                        line=command.line,
                        raw=command.raw,
                        verb=verb,
                        status="failed",
                        message=error_message,
                        data={"reason": "element_not_found", "element": args.get("element")},
                    ),
                    True,
                )
            if element is None:
                return (
                    CommandOutcome(
                        line=command.line,
                        raw=command.raw,
                        verb=verb,
                        status="failed",
                        message=f"Element #{args.get('element')} is not in the "
                        "current accessibility list.",
                        data={"reason": "element_not_found"},
                    ),
                    True,
                )
            element_index = _as_int(args.get("element"), 0)
            try:
                px, py = _element_center(element, element_index)
            except ValueError as exc:
                return (
                    CommandOutcome(
                        line=command.line,
                        raw=command.raw,
                        verb=verb,
                        status="failed",
                        message=str(exc),
                        data={"reason": "element_no_position"},
                    ),
                    True,
                )
            new_args = dict(args)
            new_args["x"] = px
            new_args["y"] = py
            draw_command = ActCommand(
                line=command.line, verb=command.verb, raw=command.raw, args=new_args
            )
        try:
            annotation: Annotation = draw.apply(draw_command)
        except ValueError as exc:
            return (
                CommandOutcome(
                    line=command.line,
                    raw=command.raw,
                    verb=verb,
                    status="failed",
                    message=str(exc),
                    data={"reason": "annotation_failed"},
                ),
                True,
            )
        return (
            CommandOutcome(
                line=command.line,
                raw=command.raw,
                verb=verb,
                status="annotated",
                message=f"Annotated {annotation.kind}.",
                annotation=annotation,
                data={"kind": annotation.kind},
            ),
            False,
        )

    def _resolve_element(
        self, raw_index: Any, elements: list[dict[str, Any]]
    ) -> tuple[dict[str, Any] | None, str | None]:
        number = _as_int(raw_index, 0)
        if isinstance(raw_index, int) and not isinstance(raw_index, bool):
            label = raw_index
        else:
            label = number
        if number < 1 or number > len(elements):
            return (
                None,
                f"Element #{label} is not in the current accessibility list.",
            )
        element = elements[number - 1]
        if not isinstance(element, dict):
            return (
                None,
                f"Element #{label} is not in the current accessibility list.",
            )
        return (element, None)

    def _invoke(self, fn: Callable[[], Any]) -> _InvokeResult:
        started = time.perf_counter()
        try:
            value = fn()
        except Exception as exc:  # noqa: BLE001 - backend failures become outcomes
            detail = str(exc).strip() or type(exc).__name__
            return _InvokeResult(
                ok=False,
                value=None,
                detail=detail,
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )
        return _InvokeResult(
            ok=True,
            value=value,
            detail="",
            duration_ms=(time.perf_counter() - started) * 1000.0,
        )

    @staticmethod
    def _string_result(result: _InvokeResult, fallback: str) -> tuple[str, str, dict[str, Any]]:
        if not result.ok:
            return ("failed", f"Backend error: {result.detail}", {"error": result.detail})
        value = result.value
        if isinstance(value, dict):
            data = dict(value)
            error = data.get("error") or data.get("message") or data.get("detail")
            if data.get("ok") is False or (error and data.get("ok") is not True):
                detail = str(error) if error else "Backend reported failure."
                payload = dict(data)
                payload.setdefault("error", detail)
                return ("failed", f"Backend error: {detail}", payload)
            message = data.get("message") or data.get("summary") or fallback
            return ("done", str(message), data)
        text = value.strip() if isinstance(value, str) else ("" if value is None else str(value))
        return ("done", text or fallback, {})

    def _run_action(  # noqa: PLR0911, PLR0912, PLR0915
        self,
        command: ActCommand,
        args: dict[str, Any],
        ctx: ActContext,
        mapper: CoordinateMapper,
        element: dict[str, Any] | None,
    ) -> tuple[CommandOutcome, float]:
        verb = command.verb
        backend = self.backend
        app_ms = 0.0

        def finish(
            status: str,
            message: str,
            data: dict[str, Any] | None = None,
            call_ms: float = 0.0,
        ) -> tuple[CommandOutcome, float]:
            return (
                CommandOutcome(
                    line=command.line,
                    raw=command.raw,
                    verb=verb,
                    status=status,
                    message=message,
                    data=data or {},
                ),
                app_ms + call_ms,
            )

        if verb == "move":
            x = _as_float(args.get("x")) or 0.0
            y = _as_float(args.get("y")) or 0.0
            mx, my = mapper.map_point(x, y)
            result = self._invoke(lambda: backend.move_pointer(mx, my))
            status, message, data = self._string_result(result, f"Moved pointer to ({mx}, {my}).")
            return finish(status, message, data, result.duration_ms)

        if verb == "click":
            button = str(args.get("button") or "left").lower()
            count = max(1, _as_int(args.get("count"), 1))
            if element is not None:
                result = self._invoke(lambda: backend.click_element(element, button, count))
                fallback = f"Clicked element #{args.get('element')}."
            else:
                x = _as_float(args.get("x")) or 0.0
                y = _as_float(args.get("y")) or 0.0
                mx, my = mapper.map_point(x, y)
                result = self._invoke(lambda: backend.click(mx, my, button, count))
                fallback = f"Clicked at ({mx}, {my})."
            status, message, data = self._string_result(result, fallback)
            return finish(status, message, data, result.duration_ms)

        if verb == "double":
            if element is not None:
                result = self._invoke(lambda: backend.click_element(element, "left", 2))
                fallback = f"Double-clicked element #{args.get('element')}."
            else:
                x = _as_float(args.get("x")) or 0.0
                y = _as_float(args.get("y")) or 0.0
                mx, my = mapper.map_point(x, y)
                result = self._invoke(lambda: backend.double_click(mx, my))
                fallback = f"Double-clicked at ({mx}, {my})."
            status, message, data = self._string_result(result, fallback)
            return finish(status, message, data, result.duration_ms)

        if verb == "drag":
            x1, y1 = mapper.map_point(
                _as_float(args.get("x1")) or 0.0, _as_float(args.get("y1")) or 0.0
            )
            x2, y2 = mapper.map_point(
                _as_float(args.get("x2")) or 0.0, _as_float(args.get("y2")) or 0.0
            )
            result = self._invoke(lambda: backend.drag(x1, y1, x2, y2))
            status, message, data = self._string_result(
                result, f"Dragged from ({x1}, {y1}) to ({x2}, {y2})."
            )
            return finish(status, message, data, result.duration_ms)

        if verb == "scroll":
            x = _as_float(args.get("x")) or 0.0
            y = _as_float(args.get("y")) or 0.0
            mx, my = mapper.map_point(x, y)
            dx = _as_int(args.get("dx"), 0)
            dy = _as_int(args.get("dy"), 0)
            result = self._invoke(lambda: backend.scroll(mx, my, dx, dy))
            status, message, data = self._string_result(
                result, f"Scrolled at ({mx}, {my}) by ({dx}, {dy})."
            )
            return finish(status, message, data, result.duration_ms)

        if verb == "type":
            body = _text(args, "text")
            if element is not None:
                result = self._invoke(lambda: backend.type_into_element(element, body))
                fallback = f"Typed into element #{args.get('element')}."
            else:
                result = self._invoke(lambda: backend.type_text(body))
                fallback = f"Typed {len(body)} character(s)."
            status, message, data = self._string_result(result, fallback)
            return finish(status, message, data, result.duration_ms)

        if verb == "press":
            keys_raw = args.get("keys")
            if keys_raw is None and element is not None:
                result = self._invoke(lambda: backend.focus_element(element))
                status, message, data = self._string_result(
                    result, f"Focused element #{args.get('element')}."
                )
                return finish(status, message, data, result.duration_ms)
            keys = [str(key) for key in keys_raw] if isinstance(keys_raw, list) else []
            if not keys and isinstance(keys_raw, str) and keys_raw:
                keys = [part.strip() for part in keys_raw.split("+") if part.strip()]
            if not keys:
                return finish(
                    "failed",
                    "No keys were specified to press.",
                    {"reason": "missing_keys"},
                )
            result = self._invoke(lambda: backend.press_keys(keys))
            status, message, data = self._string_result(
                result, f"Pressed {'+'.join(keys)}."
            )
            return finish(status, message, data, result.duration_ms)

        if verb == "hold":
            key = _single_key(args)
            if not key:
                return finish(
                    "failed", "No key was specified to hold.", {"reason": "missing_key"}
                )
            result = self._invoke(lambda: backend.hold_key(key))
            status, message, data = self._string_result(result, f"Held key {key}.")
            return finish(status, message, data, result.duration_ms)

        if verb == "release":
            key = _single_key(args)
            if not key:
                return finish(
                    "failed",
                    "No key was specified to release.",
                    {"reason": "missing_key"},
                )
            result = self._invoke(lambda: backend.release_key(key))
            status, message, data = self._string_result(result, f"Released key {key}.")
            return finish(status, message, data, result.duration_ms)

        if verb == "wait":
            ms = max(0, min(10_000, _as_int(args.get("ms"), 0)))
            if ms > 0:
                time.sleep(ms / 1000.0)
            return finish("done", f"Waited {ms} ms.")

        if verb in {"inspect", "copy"}:
            x = _as_float(args.get("x")) or 0.0
            y = _as_float(args.get("y")) or 0.0
            w = _as_float(args.get("w")) or 0.0
            h = _as_float(args.get("h")) or 0.0
            mx, my, mw, mh = mapper.map_rect(x, y, w, h)
            if verb == "inspect":
                result = self._invoke(lambda: backend.inspect(mx, my, mw, mh))
                fallback = f"Inspected region ({mx}, {my}, {mw}, {mh})."
            else:
                result = self._invoke(lambda: backend.copy_region(mx, my, mw, mh))
                fallback = f"Copied region ({mx}, {my}, {mw}, {mh})."
            if not result.ok:
                return finish(
                    "failed", f"Backend error: {result.detail}", {"error": result.detail},
                    result.duration_ms,
                )
            value = result.value
            if isinstance(value, dict):
                data = dict(value)
                error = data.get("error") or data.get("message") or data.get("detail")
                if data.get("ok") is False or (error and data.get("ok") is not True):
                    return finish(
                        "failed",
                        str(error) if error else "Backend reported failure.",
                        data,
                        result.duration_ms,
                    )
                message = data.get("message") or data.get("summary") or fallback
                return finish("done", str(message), data, result.duration_ms)
            if value is None:
                return finish("done", fallback, {}, result.duration_ms)
            return finish("done", str(value), {"result": value}, result.duration_ms)

        if verb == "open":
            target = _text(args, "target")
            result = self._invoke(lambda: backend.open_target(target))
            status, message, data = self._string_result(result, f"Opened {target}.")
            return finish(status, message, data, result.duration_ms)

        if verb == "focus":
            if element is None:
                return finish(
                    "failed",
                    f"Element #{args.get('element')} is not in the current accessibility list.",
                    {"reason": "element_not_found"},
                )
            result = self._invoke(lambda: backend.focus_element(element))
            status, message, data = self._string_result(
                result, f"Focused element #{args.get('element')}."
            )
            return finish(status, message, data, result.duration_ms)

        if verb == "find":
            query = _text(args, "query", "text")
            try:
                module = importlib.import_module("jarvis.act.targets")
                find_element = module.find_element
                raw = find_element(query, list(ctx.elements))
            except Exception as exc:  # noqa: BLE001 - missing module or search failure
                detail = str(exc).strip() or type(exc).__name__
                return finish(
                    "failed",
                    f"Element search is unavailable: {detail}",
                    {"error": detail, "query": query},
                )
            found_index: int | None = None
            found_element: dict[str, Any] | None = None
            if isinstance(raw, tuple) and len(raw) == _FIND_RESULT_LEN:
                raw_index, raw_element = raw
                if (
                    isinstance(raw_index, int)
                    and not isinstance(raw_index, bool)
                    and raw_index >= 1
                ):
                    found_index = raw_index
                if isinstance(raw_element, dict):
                    found_element = raw_element
            if found_index is None or found_element is None:
                return finish(
                    "failed",
                    f"No element matched {query!r}.",
                    {"query": query, "index": None, "element": None},
                )
            return finish(
                "done",
                f"Found element #{found_index}.",
                {"query": query, "index": found_index, "element": found_element},
            )

        return finish("failed", f"Unsupported command: {verb}.", {"reason": "unsupported_verb"})
