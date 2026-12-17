"""Stateful service wrapping the script executor for tools and the API."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from typing import Any, cast

from jarvis.act.executor import ActContext, ActExecutor, ActionBackend
from jarvis.act.grammar import parse_script
from jarvis.act.models import (
    ACT_MODES,
    ActMode,
    ActRunResult,
    CommandOutcome,
    PendingConfirmation,
)

_TASK_ACTIONS = frozenset({"add", "done", "activate", "list"})
_INT_BASE = 10


class _UnavailableBackend:
    """Fallback backend whose every action fails with a clear error."""

    def __getattr__(self, name: str) -> Callable[..., Any]:
        def _fail(*args: Any, **kwargs: Any) -> Any:
            message = "Desktop actions are unavailable in this environment."
            raise RuntimeError(message)

        return _fail


def _as_float(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def _task_index(data: dict[str, Any]) -> int | None:
    raw = data.get("index", data.get("n"))
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str):
        try:
            return int(raw.strip(), _INT_BASE)
        except ValueError:
            return None
    return None


def _pending_verb(outcomes: list[CommandOutcome], line: int) -> str:
    for outcome in reversed(outcomes):
        if outcome.status == "awaiting_confirmation" and outcome.line == line:
            return outcome.verb
    if outcomes:
        return outcomes[-1].verb
    return "confirm"


def _merge_telemetry(
    stored: dict[str, Any] | None, resumed: dict[str, Any]
) -> dict[str, Any]:
    base = dict(stored) if isinstance(stored, dict) else {}
    merged = dict(base)
    merged["dispatch_ms"] = _as_float(base.get("dispatch_ms")) + _as_float(
        resumed.get("dispatch_ms")
    )
    merged["app_response_ms"] = _as_float(base.get("app_response_ms")) + _as_float(
        resumed.get("app_response_ms")
    )
    if "finished_at" in resumed:
        merged["finished_at"] = resumed["finished_at"]
    if "started_at" not in merged and "started_at" in resumed:
        merged["started_at"] = resumed["started_at"]
    if "commands" not in merged:
        merged["commands"] = resumed.get("commands", 0)
    if "lines" not in merged:
        merged["lines"] = resumed.get("lines", 0)
    return merged


def _resolve_recorder(recorder: Any | None, clock_path: Any) -> Any | None:
    if recorder is not None:
        return recorder
    try:
        from jarvis.telemetry.clocks import SixClockRecorder  # noqa: PLC0415

        return SixClockRecorder(path=clock_path)
    except Exception:  # noqa: BLE001 - telemetry is always best effort
        return None


class ActService:
    """Owns act mode, pending confirmations, tasks, notes and clock logging."""

    def __init__(
        self,
        backend: ActionBackend | None = None,
        *,
        recorder: Any | None = None,
        mode: str | None = None,
        clock_path: Any = None,
        confirm_ttl_s: float = 30.0,
    ) -> None:
        self._backend = backend
        self._recorder = _resolve_recorder(recorder, clock_path)
        self._lock = threading.RLock()
        self.confirm_ttl_s = float(confirm_ttl_s)
        if mode is not None:
            self._mode: ActMode = self._validate_mode(mode)
        else:
            env_mode = os.environ.get("JARVIS_ACT_MODE", "").strip().lower()
            if env_mode in ACT_MODES:
                self._mode = env_mode
            else:
                self._mode = "drive"
        self.tasks: list[dict[str, Any]] = []
        self.notes: list[str] = []
        self._pending: PendingConfirmation | None = None
        self._pending_state: dict[str, Any] | None = None

    @staticmethod
    def _validate_mode(mode: str) -> ActMode:
        if mode in ACT_MODES:
            return mode
        message = f"Invalid act mode: {mode!r}. Valid modes: {', '.join(ACT_MODES)}."
        raise ValueError(message)

    @property
    def mode(self) -> ActMode:
        return self._mode

    @property
    def pending(self) -> PendingConfirmation | None:
        with self._lock:
            return self._pending

    def set_mode(self, mode: str) -> None:
        validated = self._validate_mode(mode)
        with self._lock:
            self._mode = validated

    def state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "mode": self._mode,
                "pending": self._pending.to_dict() if self._pending is not None else None,
                "tasks": [dict(task) for task in self.tasks],
                "notes": list(self.notes),
            }

    def _get_backend(self) -> ActionBackend:
        if self._backend is None:
            try:
                from jarvis.act.win_backend import build_windows_backend  # noqa: PLC0415

                self._backend = build_windows_backend()
            except Exception:  # noqa: BLE001 - fall back to an honest failing backend
                self._backend = cast(ActionBackend, _UnavailableBackend())
        return self._backend

    def elements_snapshot(self) -> list[dict[str, Any]]:
        """Best-effort current accessibility list for element references."""
        try:
            elements = self._get_backend().list_elements()
        except Exception:  # noqa: BLE001 - unavailable UIA means an empty list
            return []
        if not isinstance(elements, list):
            return []
        return [dict(item) for item in elements if isinstance(item, dict)]

    def _record(
        self,
        *,
        dispatch_ms: float,
        app_response_ms: float,
        inference_ms: float,
        turn_id: str | None,
        mode: str,
        detail: dict[str, Any],
    ) -> None:
        recorder = self._recorder
        if recorder is None:
            return
        with suppress(Exception):
            recorder.record(
                observation_ms=0.0,
                transport_ms=0.0,
                inference_ms=float(inference_ms),
                dispatch_ms=float(dispatch_ms),
                app_response_ms=float(app_response_ms),
                feedback_ms=0.0,
                turn_id=turn_id,
                mode=mode,
                detail=detail,
            )

    def _finish_telemetry(
        self,
        result: ActRunResult,
        *,
        mode: str,
        inference_ms: float,
        turn_id: str | None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        telemetry = dict(result.telemetry)
        telemetry["inference_ms"] = float(inference_ms)
        telemetry["turn_id"] = turn_id
        telemetry["mode"] = mode
        result.telemetry = telemetry
        dispatch_ms = _as_float(telemetry.get("dispatch_ms"))
        app_response_ms = _as_float(telemetry.get("app_response_ms"))
        details: dict[str, Any] = {
            "commands": telemetry.get("commands", 0),
            "outcomes": len(result.outcomes),
            "ok": result.ok,
            "pending": result.pending is not None,
        }
        if detail:
            details.update(detail)
        self._record(
            dispatch_ms=dispatch_ms,
            app_response_ms=app_response_ms,
            inference_ms=inference_ms,
            turn_id=turn_id,
            mode=mode,
            detail=details,
        )
        return telemetry

    def _apply_tasks(self, outcomes: list[CommandOutcome], result: ActRunResult) -> None:
        for outcome in outcomes:
            if outcome.verb != "task" or outcome.status != "done":
                continue
            action = str(outcome.data.get("action", ""))
            if action not in _TASK_ACTIONS:
                outcome.status = "failed"
                outcome.message = f"Unknown task action: {action!r}."
                result.ok = False
                continue
            if action == "list":
                outcome.data["tasks"] = [dict(task) for task in self.tasks]
                outcome.message = f"{len(self.tasks)} task(s)."
                continue
            if action == "add":
                title = str(outcome.data.get("title", "")).strip()
                if not title:
                    outcome.status = "failed"
                    outcome.message = "Task title cannot be empty."
                    result.ok = False
                    continue
                self.tasks.append({"title": title, "status": "open", "active": False})
                index = len(self.tasks)
                outcome.data["index"] = index
                outcome.data["title"] = title
                outcome.message = f"Added task {index}: {title}."
                continue
            task_idx = _task_index(outcome.data)
            if task_idx is None or task_idx < 1 or task_idx > len(self.tasks):
                shown = (
                    str(task_idx)
                    if task_idx is not None
                    else str(outcome.data.get("index", "?"))
                )
                outcome.status = "failed"
                outcome.message = f"Task {shown} does not exist."
                outcome.data["error"] = "invalid_index"
                result.ok = False
                continue
            task = self.tasks[task_idx - 1]
            if action == "done":
                task["status"] = "done"
                outcome.message = f"Marked task {task_idx} done: {task['title']}."
            else:
                for position, entry in enumerate(self.tasks):
                    entry["active"] = position == task_idx - 1
                outcome.message = f"Activated task {task_idx}: {task['title']}."
            outcome.data["index"] = task_idx
            outcome.data["title"] = str(task["title"])
            outcome.data["status"] = str(task["status"])

    def _compute_ok(self, result: ActRunResult) -> None:
        # A pending step is not a failure, but it must not mask an earlier
        # failed or blocked outcome in the same script.
        result.ok = not any(
            outcome.status in {"failed", "blocked"} for outcome in result.outcomes
        )

    def _store_pending(  # noqa: PLR0913 - internal state snapshot helper
        self,
        *,
        pending: PendingConfirmation,
        resume_text: str,
        line_offset: int,
        context: ActContext,
        outcomes: list[CommandOutcome],
        annotations: list[Any],
        spoken: list[str],
        notes: list[str],
        done: str | None,
        telemetry: dict[str, Any],
        turn_id: str | None,
    ) -> None:
        self._pending = pending
        self._pending_state = {
            "resume_text": resume_text,
            "line_offset": line_offset,
            "context": context,
            "outcomes": list(outcomes),
            "annotations": list(annotations),
            "spoken": list(spoken),
            "notes": list(notes),
            "done": done,
            "telemetry": dict(telemetry),
            "turn_id": turn_id,
            "pending_verb": _pending_verb(outcomes, pending.command_line),
        }

    def run_script(  # noqa: PLR0913 - mirrors the public API contract
        self,
        script: str,
        *,
        elements: list[dict[str, Any]] | None = None,
        screen_bounds: dict[str, float] | None = None,
        front_app: str | None = None,
        compose_like: bool = False,
        sensitive_field: bool = False,
        danger_target: bool = False,
        confirm_enabled: bool = True,
        confirmed: bool = False,
        inference_ms: float = 0.0,
        turn_id: str | None = None,
    ) -> ActRunResult:
        with self._lock:
            self._pending = None
            self._pending_state = None
            context = ActContext(
                mode=self._mode,
                elements=list(elements) if elements is not None else [],
                screen_bounds=dict(screen_bounds) if screen_bounds is not None else None,
                front_app=front_app,
                compose_like=bool(compose_like),
                sensitive_field=bool(sensitive_field),
                confirm_enabled=bool(confirm_enabled),
                danger_target=bool(danger_target),
            )
            executor = ActExecutor(self._get_backend(), confirm_ttl_s=self.confirm_ttl_s)
            result = executor.execute_script(script, context=context, confirmed=confirmed)
            self._apply_tasks(result.outcomes, result)
            self.notes.extend(result.notes)
            self._compute_ok(result)
            self._finish_telemetry(
                result,
                mode=self._mode,
                inference_ms=inference_ms,
                turn_id=turn_id,
                detail={"script": True},
            )
            if result.pending is not None:
                lines = script.splitlines()
                start = max(0, result.pending.command_line - 1)
                resume_text = "\n".join(lines[start:]) if start < len(lines) else script
                self._store_pending(
                    pending=result.pending,
                    resume_text=resume_text,
                    line_offset=result.pending.command_line - 1,
                    context=context,
                    outcomes=result.outcomes,
                    annotations=result.annotations,
                    spoken=result.spoken,
                    notes=result.notes,
                    done=result.done,
                    telemetry=result.telemetry,
                    turn_id=turn_id,
                )
            return result

    def confirm(  # noqa: PLR0912, PLR0915
        self, confirmation_id: str, approve: bool
    ) -> ActRunResult:
        with self._lock:
            pending = self._pending
            state = self._pending_state
            if pending is None or state is None or pending.id != confirmation_id:
                return ActRunResult(
                    ok=False,
                    mode=self._mode,
                    outcomes=[
                        CommandOutcome(
                            line=0,
                            raw="",
                            verb="confirm",
                            status="failed",
                            message="There is no pending confirmation with that id.",
                        )
                    ],
                    annotations=[],
                    pending=None,
                )

            context: ActContext = replace(state["context"], mode=self._mode)
            stored_outcomes: list[CommandOutcome] = list(state["outcomes"])
            stored_annotations: list[Any] = list(state["annotations"])
            stored_spoken: list[str] = list(state["spoken"])
            stored_notes: list[str] = list(state["notes"])
            stored_done: str | None = state["done"]
            stored_telemetry: dict[str, Any] = dict(state["telemetry"])
            turn_id: str | None = state["turn_id"]
            pending_verb = str(state.get("pending_verb") or "confirm")

            if time.time() > pending.expires_at:
                self._pending = None
                self._pending_state = None
                return ActRunResult(
                    ok=False,
                    mode=context.mode,
                    outcomes=[
                        CommandOutcome(
                            line=pending.command_line,
                            raw=pending.command_raw,
                            verb=pending_verb,
                            status="failed",
                            message="Confirmation timed out; nothing was run.",
                        )
                    ],
                    annotations=stored_annotations,
                    pending=None,
                    spoken=stored_spoken,
                    notes=stored_notes,
                    done=stored_done,
                    telemetry=stored_telemetry,
                )

            if not approve:
                self._pending = None
                self._pending_state = None
                outcomes = [
                    outcome
                    for outcome in stored_outcomes
                    if outcome.status != "awaiting_confirmation"
                ]
                outcomes.append(
                    CommandOutcome(
                        line=pending.command_line,
                        raw=pending.command_raw,
                        verb=pending_verb,
                        status="blocked",
                        message="Cancelled by user.",
                        data={"reason": "cancelled"},
                    )
                )
                resume_text: str = state["resume_text"]
                offset = int(state["line_offset"])
                relative_pending_line = pending.command_line - offset
                parsed = parse_script(resume_text)
                for command in parsed.commands:
                    if command.line == relative_pending_line:
                        continue
                    outcomes.append(
                        CommandOutcome(
                            line=command.line + offset,
                            raw=command.raw,
                            verb=command.verb,
                            status="skipped",
                            message="Not run because the confirmation was cancelled.",
                            data={"reason": "cancelled"},
                        )
                    )
                return ActRunResult(
                    ok=True,
                    mode=context.mode,
                    outcomes=outcomes,
                    annotations=stored_annotations,
                    pending=None,
                    spoken=stored_spoken,
                    notes=stored_notes,
                    done=stored_done,
                    telemetry=stored_telemetry,
                )

            resume_text = state["resume_text"]
            offset = int(state["line_offset"])
            relative_pending_line = pending.command_line - offset
            self._pending = None
            self._pending_state = None
            executor = ActExecutor(self._get_backend(), confirm_ttl_s=self.confirm_ttl_s)
            resumed = executor.execute_script(
                resume_text,
                context=context,
                confirmed=False,
                confirm_line=relative_pending_line,
            )
            resumed_outcomes = [
                replace(outcome, line=outcome.line + offset)
                for outcome in resumed.outcomes
            ]
            self._apply_tasks(resumed_outcomes, resumed)
            self.notes.extend(resumed.notes)

            combined_outcomes = [
                *(
                    outcome
                    for outcome in stored_outcomes
                    if outcome.status != "awaiting_confirmation"
                ),
                *resumed_outcomes,
            ]
            if any(outcome.verb == "clear" for outcome in resumed_outcomes):
                combined_annotations = list(resumed.annotations)
            else:
                combined_annotations = [*stored_annotations, *resumed.annotations]
            combined_spoken = [*stored_spoken, *resumed.spoken]
            combined_notes = [*stored_notes, *resumed.notes]
            done_text = resumed.done if resumed.done is not None else stored_done
            merged_telemetry = _merge_telemetry(stored_telemetry, resumed.telemetry)

            if resumed.pending is not None:
                relative_line = resumed.pending.command_line
                absolute_line = relative_line + offset
                adjusted_pending = replace(resumed.pending, command_line=absolute_line)
                result = ActRunResult(
                    ok=True,
                    mode=resumed.mode,
                    outcomes=combined_outcomes,
                    annotations=combined_annotations,
                    pending=adjusted_pending,
                    spoken=combined_spoken,
                    notes=combined_notes,
                    done=done_text,
                    telemetry=merged_telemetry,
                )
                self._compute_ok(result)
                self._finish_telemetry(
                    result,
                    mode=resumed.mode,
                    inference_ms=0.0,
                    turn_id=turn_id,
                    detail={"resumed": True, "still_pending": True},
                )
                result.telemetry["inference_ms"] = _as_float(
                    stored_telemetry.get("inference_ms")
                )
                if resumed.pending is not None:
                    resume_lines = resume_text.splitlines()
                    start = max(0, relative_line - 1)
                    next_text = (
                        "\n".join(resume_lines[start:])
                        if start < len(resume_lines)
                        else resume_text
                    )
                    self._store_pending(
                        pending=adjusted_pending,
                        resume_text=next_text,
                        line_offset=offset + relative_line - 1,
                        context=context,
                        outcomes=combined_outcomes,
                        annotations=combined_annotations,
                        spoken=combined_spoken,
                        notes=combined_notes,
                        done=done_text,
                        telemetry=result.telemetry,
                        turn_id=turn_id,
                    )
                return result

            result = ActRunResult(
                ok=True,
                mode=resumed.mode,
                outcomes=combined_outcomes,
                annotations=combined_annotations,
                pending=None,
                spoken=combined_spoken,
                notes=combined_notes,
                done=done_text,
                telemetry=merged_telemetry,
            )
            self._compute_ok(result)
            self._finish_telemetry(
                result,
                mode=resumed.mode,
                inference_ms=0.0,
                turn_id=turn_id,
                detail={"resumed": True},
            )
            result.telemetry["inference_ms"] = _as_float(stored_telemetry.get("inference_ms"))
            return result


_ACT_SERVICE: ActService | None = None
_ACT_SERVICE_LOCK = threading.Lock()


def get_act_service() -> ActService:
    global _ACT_SERVICE  # noqa: PLW0603 - module singleton per contract
    with _ACT_SERVICE_LOCK:
        if _ACT_SERVICE is None:
            _ACT_SERVICE = ActService()
        return _ACT_SERVICE


def reset_act_service() -> None:
    global _ACT_SERVICE  # noqa: PLW0603 - module singleton per contract
    with _ACT_SERVICE_LOCK:
        _ACT_SERVICE = None
