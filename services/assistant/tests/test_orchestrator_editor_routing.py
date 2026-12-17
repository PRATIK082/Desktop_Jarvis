"""Editor/IDE requests classify, advertise, and execute through the orchestrator.

Hermetic: the real registry/classifier are used, while EditorControl.execute
is replaced with an in-memory recording stub so no OS/UI action ever runs.
"""

from __future__ import annotations

from typing import Any, cast

import pytest

import jarvis.orchestration.orchestrator as orchestrator_module
from jarvis.orchestration.events import AssistantEvent, ToolResultEvent, TranscriptEvent
from jarvis.orchestration.orchestrator import (
    CATEGORY_CONVERSATION,
    CATEGORY_LOCAL_ACTION,
    Orchestrator,
    _relevant_tools,
)
from jarvis.policy.engine import PolicyEngine
from jarvis.tools.registry import ToolRegistry, ToolResult, build_default_registry
from jarvis.tools.win.editor import EditorControl


def _orchestrator(llm: Any = None, registry: ToolRegistry | None = None) -> Orchestrator:
    return Orchestrator(
        ollama=cast(Any, llm if llm is not None else object()),
        registry=registry if registry is not None else ToolRegistry(),
        policy=PolicyEngine(),
    )


@pytest.mark.parametrize(
    "utterance",
    [
        "find clean_spoken_text in VS Code",
        "switch tab in VS Code",
        "quick open main.py in VS Code",
        "save the file in VS Code",
        "run command format document in VS Code",
        "find main.py in IntelliJ",
        "switch tabs in PyCharm",
        "jump to app.py in Visual Studio Code",
    ],
)
def test_editor_requests_classify_as_local_action(utterance: str) -> None:
    assert _orchestrator()._classify(utterance) == CATEGORY_LOCAL_ACTION  # noqa: SLF001


@pytest.mark.parametrize(
    "utterance",
    [
        "how do I find text in VS Code",
        "what is VS Code",
        "how do I switch tabs in VS Code",
    ],
)
def test_editor_questions_stay_conversation(utterance: str) -> None:
    assert _orchestrator()._classify(utterance) == CATEGORY_CONVERSATION  # noqa: SLF001


@pytest.mark.parametrize(
    "utterance",
    [
        "find clean_spoken_text in VS Code",
        "switch tab in VS Code",
        "quick open main.py in VS Code",
        "save the file in IntelliJ",
    ],
)
def test_editor_requests_advertise_editor_control(utterance: str) -> None:
    registry = build_default_registry()
    ids = {tool.id for tool in _relevant_tools(registry.list_tools(), utterance)}
    assert "editor_control" in ids
    assert "act" in ids


class _EditorLLM:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.messages: list[dict[str, Any]] = []

    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        self.messages = list(kwargs["messages"])
        return dict(self.payload)

    async def chat_stream(self, **kwargs: Any) -> Any:
        del kwargs
        yield "Unexpected streamed fallback."


def _install_recording_editor(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    received: list[dict[str, Any]] = []

    def _fake_execute(self: Any, args: dict[str, Any]) -> ToolResult:
        received.append(dict(args))
        action = str(args.get("action") or "")
        if action == "find_text":
            message = "Sent find 'clean_spoken_text' to Visual Studio Code."
        else:
            message = "Sent Ctrl+Tab to Visual Studio Code."
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"action": action},
            message=message,
            verdict="done",
        )

    monkeypatch.setattr(EditorControl, "execute", _fake_execute)
    return received


def _catalog_text(llm: _EditorLLM) -> str:
    return "\n".join(
        str(message.get("content", ""))
        for message in llm.messages
        if message.get("role") == "system"
    )


def _assert_clean_transcript(events: list[AssistantEvent], needle: str) -> None:
    tool_events = [event for event in events if isinstance(event, ToolResultEvent)]
    assert len(tool_events) == 1
    assert tool_events[0].tool_id == "editor_control"
    assert tool_events[0].success is True
    assert tool_events[0].verdict == "done"

    spoken = "\n".join(
        event.text
        for event in events
        if isinstance(event, TranscriptEvent) and event.role == "assistant"
    )
    streamed = "".join(getattr(event, "delta", "") for event in events)
    combined = f"{spoken} {streamed}"
    assert needle in combined
    for text in (spoken, streamed):
        assert "```" not in text
        assert '"action"' not in text
        assert '"tool_calls"' not in text
        assert '"args"' not in text


@pytest.mark.asyncio
async def test_run_turn_finds_text_in_vscode_via_canonical_tool_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(orchestrator_module, "append_turn", lambda record: None)
    received = _install_recording_editor(monkeypatch)
    llm = _EditorLLM(
        {
            "tool_calls": [
                {
                    "tool_id": "editor_control",
                    "arguments": {"action": "find_text", "query": "clean_spoken_text"},
                }
            ],
            "text": "",
        }
    )
    registry = build_default_registry()
    orch = _orchestrator(llm, registry)
    events = [
        event
        async for event in orch.run_turn(
            user_input="find clean_spoken_text in VS Code",
            conversation_id="c-editor",
            request_id="r-editor-find",
            model="m",
        )
    ]
    assert received == [{"action": "find_text", "query": "clean_spoken_text"}]
    catalog = _catalog_text(llm)
    assert "- editor_control:" in catalog
    _assert_clean_transcript(events, "clean_spoken_text")
    metrics = [
        event
        for event in events
        if getattr(event, "type", "") == "latency_metric"
    ]
    assert metrics


@pytest.mark.asyncio
async def test_run_loop_switches_tab_via_action_json_in_vscode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received = _install_recording_editor(monkeypatch)
    llm = _EditorLLM(
        {
            "tool_calls": [],
            "text": '```json\n{"action": "editor_control", "args": {"action": "switch_tab"}}\n```',
        }
    )
    registry = build_default_registry()
    orch = _orchestrator(llm, registry)
    user_input = "switch tab in VS Code"
    category = orch._classify(user_input)  # noqa: SLF001
    assert category == CATEGORY_LOCAL_ACTION
    turn = orchestrator_module.TurnRecord(
        request_id="r-editor-tab",
        conversation_id="c-editor",
        user_input=user_input,
        category=category,
    )
    events = [
        event
        async for event in orch._run_loop(  # noqa: SLF001
            user_input=user_input,
            category=category,
            context={},
            request_id="r-editor-tab",
            conversation_id="c-editor",
            turn=turn,
            model="m",
        )
    ]
    assert received == [{"action": "switch_tab"}]
    catalog = _catalog_text(llm)
    assert "- editor_control:" in catalog
    _assert_clean_transcript(events, "Ctrl+Tab")
