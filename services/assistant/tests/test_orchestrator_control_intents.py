"""Orchestrator control-intent handling: mode switches, confirm/cancel, status.

Hermetic: the act service is a small in-memory double, no OS actions run, and
conversation persistence is stubbed out.
"""

from __future__ import annotations

from typing import Any, cast

import pytest

import jarvis.orchestration.orchestrator as orchestrator_module
from jarvis.act.models import ActRunResult, CommandOutcome, PendingConfirmation
from jarvis.orchestration.events import (
    ActStateEvent,
    AssistantErrorEvent,
    LatencyMetricEvent,
    ToolResultEvent,
    TranscriptEvent,
)
from jarvis.orchestration.orchestrator import Orchestrator, TurnRecord
from jarvis.policy.engine import PolicyEngine
from jarvis.providers.base import MockOllamaProvider
from jarvis.tools.registry import ToolRegistry

_PENDING = {
    "id": "p1",
    "command_line": 2,
    "command_raw": 'delete "notes.txt"',
    "reason": "destructive action",
    "expires_at": 1234567890.0,
    "ttl_s": 30.0,
}
_SERVICE_IMPORT_ERROR = "service import failed"
_PARSER_ERROR = "parser exploded"


def _approve_result() -> ActRunResult:
    return ActRunResult(
        ok=True,
        mode="drive",
        outcomes=[
            CommandOutcome(
                line=2,
                raw='delete "notes.txt"',
                verb="delete",
                status="done",
                message="Deleted notes file.",
            )
        ],
        annotations=[],
        telemetry={},
    )


def _cancel_result() -> ActRunResult:
    return ActRunResult(
        ok=True,
        mode="drive",
        outcomes=[
            CommandOutcome(
                line=2,
                raw='delete "notes.txt"',
                verb="delete",
                status="blocked",
                message="Cancelled by user.",
            )
        ],
        annotations=[],
        telemetry={},
    )


class _FakeActService:
    def __init__(self, *, mode: str = "drive", pending: dict[str, Any] | None = None) -> None:
        self.mode = mode
        self.pending = pending
        self.tasks: list[dict[str, Any]] = []
        self.notes: list[str] = []
        self.set_mode_calls: list[str] = []
        self.confirm_calls: list[tuple[str, bool]] = []
        self.confirm_error: Exception | None = None
        self.set_mode_error: Exception | None = None
        self.result: ActRunResult | None = None

    def state(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "pending": dict(self.pending) if isinstance(self.pending, dict) else None,
            "tasks": [dict(task) for task in self.tasks],
            "notes": list(self.notes),
        }

    def set_mode(self, mode: str) -> None:
        if self.set_mode_error is not None:
            raise self.set_mode_error
        self.set_mode_calls.append(mode)
        self.mode = mode

    def confirm(self, confirmation_id: str, approve: bool) -> ActRunResult:
        if self.confirm_error is not None:
            raise self.confirm_error
        self.confirm_calls.append((confirmation_id, approve))
        if self.result is not None:
            if self.result.pending is None:
                self.pending = None
            return self.result
        self.pending = None
        return _approve_result() if approve else _cancel_result()


def _install_service(monkeypatch: pytest.MonkeyPatch, service: Any) -> None:
    monkeypatch.setattr(
        "jarvis.act.service.get_act_service", lambda: service, raising=False
    )


def _install_persistence(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    monkeypatch.setattr(orchestrator_module, "append_turn", records.append)
    return records


def _orchestrator() -> Orchestrator:
    return Orchestrator(
        ollama=MockOllamaProvider(),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )


async def _run(
    user_input: str, *, request_id: str = "r1", conversation_id: str = "c1"
) -> list[Any]:
    return [
        event
        async for event in _orchestrator().run_turn(
            user_input=user_input,
            conversation_id=conversation_id,
            request_id=request_id,
        )
    ]


def _transcripts(events: list[Any]) -> list[TranscriptEvent]:
    return [
        event
        for event in events
        if isinstance(event, TranscriptEvent) and event.role == "assistant"
    ]


@pytest.mark.asyncio
async def test_mode_switch_updates_service_emits_state_and_persists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _FakeActService(mode="drive")
    _install_service(monkeypatch, service)
    records = _install_persistence(monkeypatch)

    events = await _run("guide mode", request_id="r-mode", conversation_id="c-mode")

    assert service.set_mode_calls == ["guide"]
    state_events = [event for event in events if isinstance(event, ActStateEvent)]
    assert len(state_events) == 1
    state_event = state_events[0]
    assert state_event.mode == "guide"
    assert state_event.pending is None
    assert state_event.request_id == "r-mode"
    assert state_event.conversation_id == "c-mode"

    spoken = _transcripts(events)
    assert len(spoken) == 1
    assert spoken[0].is_final is True
    assert spoken[0].text == "Switched to guide mode."
    assert any(
        isinstance(event, LatencyMetricEvent) and event.name == "total_turn"
        for event in events
    )
    assert any(
        event.type == "state_transition" and event.to_state == "idle"
        for event in events
    )
    assert len(records) == 1
    assert records[0]["final_response"] == spoken[0].text
    assert not [event for event in events if isinstance(event, AssistantErrorEvent)]


@pytest.mark.asyncio
async def test_take_control_switches_back_to_drive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _FakeActService(mode="guide")
    _install_service(monkeypatch, service)
    _install_persistence(monkeypatch)

    events = await _run("take control")

    assert service.set_mode_calls == ["drive"]
    state_event = next(event for event in events if isinstance(event, ActStateEvent))
    assert state_event.mode == "drive"
    assert _transcripts(events)[0].text == "Switched to drive mode."


@pytest.mark.asyncio
async def test_mode_switch_error_is_spoken_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _FakeActService(mode="guide")
    service.set_mode_error = RuntimeError("mode backend unavailable")
    _install_service(monkeypatch, service)
    _install_persistence(monkeypatch)

    events = await _run("take control")

    assert _transcripts(events)[0].text == "I could not switch to drive mode right now."
    assert not [event for event in events if isinstance(event, AssistantErrorEvent)]
    assert any(
        event.type == "state_transition" and event.to_state == "idle"
        for event in events
    )


@pytest.mark.asyncio
async def test_voice_confirm_approves_pending_action_and_emits_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _FakeActService(mode="drive", pending=dict(_PENDING))
    service.result = _approve_result()
    _install_service(monkeypatch, service)
    records = _install_persistence(monkeypatch)

    events = await _run("yes", request_id="r-confirm", conversation_id="c-confirm")

    assert service.confirm_calls == [("p1", True)]
    result_events = [event for event in events if isinstance(event, ToolResultEvent)]
    assert len(result_events) == 1
    result_event = result_events[0]
    assert result_event.tool_id == "act"
    assert result_event.success is True
    assert result_event.verdict == "done"
    assert result_event.result is not None
    assert result_event.result["outcomes"][0]["message"] == "Deleted notes file."
    assert result_event.request_id == "r-confirm"
    assert result_event.conversation_id == "c-confirm"

    state_events = [event for event in events if isinstance(event, ActStateEvent)]
    assert len(state_events) == 1
    assert state_events[0].pending is None
    assert events.index(state_events[0]) > events.index(result_event)

    spoken = _transcripts(events)
    assert len(spoken) == 1
    assert spoken[0].is_final is True
    assert spoken[0].text == "Deleted notes file."
    assert records[0]["tool_results"][0]["tool_id"] == "act"


@pytest.mark.asyncio
async def test_voice_cancel_cancels_pending_action_and_emits_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _FakeActService(mode="drive", pending=dict(_PENDING))
    service.result = _cancel_result()
    _install_service(monkeypatch, service)
    _install_persistence(monkeypatch)

    events = await _run("no")

    assert service.confirm_calls == [("p1", False)]
    result_event = next(event for event in events if isinstance(event, ToolResultEvent))
    assert result_event.tool_id == "act"
    assert result_event.success is True
    assert result_event.result is not None
    assert result_event.result["outcomes"][0]["status"] == "blocked"
    state_event = next(event for event in events if isinstance(event, ActStateEvent))
    assert state_event.pending is None
    assert _transcripts(events)[0].text == "Cancelled."


@pytest.mark.asyncio
async def test_confirm_that_fails_reports_failure_honestly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _FakeActService(mode="drive", pending=dict(_PENDING))
    service.result = ActRunResult(
        ok=False,
        mode="drive",
        outcomes=[
            CommandOutcome(
                line=2,
                raw='delete "notes.txt"',
                verb="delete",
                status="failed",
                message="File is in use.",
            )
        ],
        annotations=[],
        telemetry={},
    )
    _install_service(monkeypatch, service)
    _install_persistence(monkeypatch)

    events = await _run("confirm")

    result_event = next(event for event in events if isinstance(event, ToolResultEvent))
    assert result_event.success is False
    assert result_event.verdict == "failed"
    assert _transcripts(events)[0].text == "That did not work: File is in use."


@pytest.mark.asyncio
async def test_confirm_with_another_pending_step_keeps_ask_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _FakeActService(mode="drive", pending=dict(_PENDING))
    next_pending = {
        "id": "p2",
        "command_line": 3,
        "command_raw": 'move "a.txt" "b.txt"',
        "reason": "destructive action",
        "expires_at": 1234567890.0,
        "ttl_s": 30.0,
    }
    service.result = ActRunResult(
        ok=True,
        mode="drive",
        outcomes=[],
        annotations=[],
        pending=PendingConfirmation(
            id=next_pending["id"],
            command_line=3,
            command_raw=str(next_pending["command_raw"]),
            reason=str(next_pending["reason"]),
            expires_at=float(next_pending["expires_at"]),
            ttl_s=float(next_pending["ttl_s"]),
        ),
        telemetry={},
    )
    service.pending = dict(next_pending)
    _install_service(monkeypatch, service)
    _install_persistence(monkeypatch)

    events = await _run("approve")

    result_event = next(event for event in events if isinstance(event, ToolResultEvent))
    assert result_event.verdict == "ask"
    assert result_event.success is True
    spoken = _transcripts(events)[0].text.lower()
    assert "confirm" in spoken
    assert "move" in spoken


@pytest.mark.asyncio
async def test_status_reports_mode_without_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _FakeActService(mode="guide")
    _install_service(monkeypatch, service)
    _install_persistence(monkeypatch)

    events = await _run("what mode")

    state_event = next(event for event in events if isinstance(event, ActStateEvent))
    assert state_event.mode == "guide"
    spoken = _transcripts(events)[0].text
    assert "guide" in spoken.replace("dry_run", "dry run")
    assert "no pending confirmation" in spoken.lower()


@pytest.mark.asyncio
async def test_status_reports_pending_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _FakeActService(mode="drive", pending=dict(_PENDING))
    _install_service(monkeypatch, service)
    _install_persistence(monkeypatch)

    events = await _run("control status")

    state_event = next(event for event in events if isinstance(event, ActStateEvent))
    assert state_event.pending is not None
    assert state_event.pending["id"] == "p1"
    spoken = _transcripts(events)[0].text
    assert "drive" in spoken
    assert "pending confirmation" in spoken.lower()
    assert 'delete "notes.txt"' in spoken
    assert "cancel" in spoken.lower()


@pytest.mark.asyncio
async def test_service_unavailable_is_graceful(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom() -> Any:
        raise RuntimeError(_SERVICE_IMPORT_ERROR)

    monkeypatch.setattr("jarvis.act.service.get_act_service", _boom, raising=False)
    _install_persistence(monkeypatch)

    events = await _run("take control")

    assert not [event for event in events if isinstance(event, AssistantErrorEvent)]
    spoken = _transcripts(events)
    assert len(spoken) == 1
    assert "unavailable" in spoken[0].text.lower()
    assert any(
        event.type == "state_transition" and event.to_state == "idle"
        for event in events
    )


def test_ordinary_commands_are_not_stolen_by_control_intents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _FakeActService(mode="drive")
    _install_service(monkeypatch, service)
    orchestrator = _orchestrator()
    turn = TurnRecord(
        request_id="r1", conversation_id="c1", user_input="open C drive", category="conversation"
    )

    handled = orchestrator._handle_control_intent(  # noqa: SLF001
        "open C drive", "r1", "c1", turn
    )
    handled_gmail = orchestrator._handle_control_intent(  # noqa: SLF001
        "open gmail", "r1", "c1", turn
    )
    handled_yes_no_pending = orchestrator._handle_control_intent(  # noqa: SLF001
        "yes", "r1", "c1", turn
    )

    assert handled is None
    assert handled_gmail is None
    assert handled_yes_no_pending is None
    assert service.set_mode_calls == []
    assert service.confirm_calls == []


def test_control_handler_parse_error_falls_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _FakeActService(mode="drive")
    _install_service(monkeypatch, service)

    def _bad_parse(*args: Any, **kwargs: Any) -> Any:
        raise ValueError(_PARSER_ERROR)

    monkeypatch.setattr(orchestrator_module, "parse_control_intent", _bad_parse)
    orchestrator = Orchestrator(
        ollama=cast(Any, MockOllamaProvider()),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )
    turn = TurnRecord(
        request_id="r1", conversation_id="c1", user_input="guide mode", category="conversation"
    )

    assert orchestrator._handle_control_intent("guide mode", "r1", "c1", turn) is None  # noqa: SLF001
    assert service.set_mode_calls == []
