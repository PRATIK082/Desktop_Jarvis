"""Hermetic tests for ActStateEvent defaults and serialization."""

from __future__ import annotations

from datetime import datetime

from jarvis.orchestration.events import ActStateEvent, event_to_dict


def test_act_state_event_defaults() -> None:
    event = ActStateEvent()

    assert event.type == "act_state"
    assert event.mode == "drive"
    assert event.pending is None
    assert event.tasks == []
    assert event.notes == []
    assert event.request_id == ""
    assert event.conversation_id == ""
    assert isinstance(event.timestamp, str)
    assert event.timestamp
    datetime.fromisoformat(event.timestamp)


def test_act_state_event_mutable_defaults_are_not_shared() -> None:
    first = ActStateEvent()
    second = ActStateEvent()

    first.tasks.append({"id": "task-1", "status": "running"})
    first.notes.append("note")

    assert second.tasks == []
    assert second.notes == []


def test_event_to_dict_serializes_act_state_event() -> None:
    event = ActStateEvent(
        mode="guide",
        pending={"id": "pending-1", "summary": "click #1"},
        tasks=[{"id": "task-1", "status": "done"}],
        notes=["ready"],
        timestamp="2026-12-17T00:00:00+00:00",
        request_id="req-1",
        conversation_id="conv-1",
    )

    payload = event_to_dict(event)

    assert payload == {
        "type": "act_state",
        "mode": "guide",
        "pending": {"id": "pending-1", "summary": "click #1"},
        "tasks": [{"id": "task-1", "status": "done"}],
        "notes": ["ready"],
        "timestamp": "2026-12-17T00:00:00+00:00",
        "request_id": "req-1",
        "conversation_id": "conv-1",
    }


def test_event_to_dict_omits_none_pending() -> None:
    event = ActStateEvent(request_id="req-2", conversation_id="conv-2")

    payload = event_to_dict(event)

    assert payload["type"] == "act_state"
    assert payload["mode"] == "drive"
    assert "pending" not in payload
    assert payload["tasks"] == []
    assert payload["notes"] == []
    assert payload["request_id"] == "req-2"
    assert payload["conversation_id"] == "conv-2"
