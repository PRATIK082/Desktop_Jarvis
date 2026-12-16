"""Session control: start a fresh session or go back to an older one.

Live report: there was no way to say "start a new session" or "go back to the
previous session" and have it happen, so the user had to switch by hand while
the assistant kept answering into whatever thread was open.
"""

from __future__ import annotations

from typing import Any, cast

import pytest

import jarvis.orchestration.orchestrator as orchestrator_module
from jarvis.orchestration.events import SessionEvent
from jarvis.orchestration.orchestrator import Orchestrator, _session_intent
from jarvis.policy.engine import PolicyEngine
from jarvis.tools.registry import ToolRegistry

_MODEL_ERROR = "the model must not be called to switch sessions"


class _UnusedModel:
    """A model that must never be asked anything during a session switch."""

    async def chat_stream(self, **kwargs: Any) -> Any:
        raise AssertionError(_MODEL_ERROR)
        yield ""  # pragma: no cover - keeps this an async generator

    async def chat_structured(self, **kwargs: Any) -> Any:
        raise AssertionError(_MODEL_ERROR)


def _orchestrator() -> Orchestrator:
    return Orchestrator(
        ollama=cast(Any, _UnusedModel()),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("start a new session", "new"),
        ("can you start a new conversation", "new"),
        ("let's start over", "new"),
        ("go back to the previous session", "resume"),
        ("continue where we left off", "resume"),
        ("resume the last session", "resume"),
    ],
)
def test_session_requests_are_recognised(text: str, expected: str) -> None:
    assert _session_intent(text) == expected


@pytest.mark.parametrize(
    "text",
    ["how do I start a new session", "what is a session", "tell me a joke"],
)
def test_questions_about_sessions_are_left_to_the_model(text: str) -> None:
    assert _session_intent(text) is None


@pytest.mark.asyncio
async def test_a_new_session_turn_asks_the_ui_to_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved: list[dict[str, Any]] = []
    monkeypatch.setattr(orchestrator_module, "append_turn", saved.append)
    orch = _orchestrator()

    events = [event async for event in orch.run_turn("start a new session", "c1", "r1")]

    sessions = [event for event in events if isinstance(event, SessionEvent)]
    assert len(sessions) == 1
    assert sessions[0].action == "new"
    spoken = [event.text for event in events if getattr(event, "role", "") == "assistant"]
    assert spoken == ["Starting a new session."]
    assert saved
    assert saved[0]["final_response"] == "Starting a new session."


@pytest.mark.asyncio
async def test_a_resume_turn_asks_the_ui_for_the_previous_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(orchestrator_module, "append_turn", lambda record: None)
    orch = _orchestrator()

    events = [event async for event in orch.run_turn("go back to the previous session", "c2", "r2")]

    sessions = [event for event in events if isinstance(event, SessionEvent)]
    assert len(sessions) == 1
    assert sessions[0].action == "resume"
    assert sessions[0].conversation_id == "c2"
