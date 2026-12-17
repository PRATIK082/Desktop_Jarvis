"""Robust tool-proposal fallback and recovery tests for the orchestrator.

Hermetic: fake providers only, no real model or OS actions.
"""

from __future__ import annotations

from typing import Any

import pytest

import jarvis.orchestration.orchestrator as orchestrator_module
from jarvis.orchestration.events import AssistantEvent, TranscriptEvent
from jarvis.orchestration.orchestrator import (
    FIRST_TOKEN_TIMEOUT_S,
    RETRY_ANSWER_TIMEOUT_S,
    TOOL_PROPOSAL_TIMEOUT_S,
    Orchestrator,
    TurnRecord,
)
from jarvis.policy.engine import PolicyEngine, RiskLevel
from jarvis.tools.registry import Tool, ToolDefinition, ToolRegistry, ToolResult

_STRUCTURED_UNSUPPORTED = "structured output unsupported"
_EXPECTED_PROPOSAL_TIMEOUT_S = 8.0
_EXPECTED_FIRST_TOKEN_TIMEOUT_S = 5.0
_EXPECTED_RETRY_TIMEOUT_S = 5.0


class _EchoTool(Tool):
    def execute(self, args: dict[str, Any]) -> ToolResult:
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"text": args.get("text", "")},
            verdict="done",
            message=f"Echoed {args.get('text', '')}.",
        )


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        _EchoTool(
            ToolDefinition(
                id="demo",
                description="echo text",
                input_schema={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_1,
                permission_category="test",
                timeout_s=5.0,
            )
        )
    )
    registry.register(
        _EchoTool(
            ToolDefinition(
                id="act",
                description="run a desktop script",
                input_schema={
                    "type": "object",
                    "properties": {"script": {"type": "string"}},
                    "required": ["script"],
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_2,
                permission_category="desktop_control",
                timeout_s=5.0,
            )
        )
    )
    return registry


def _orchestrator(llm: Any, *, registry: ToolRegistry | None = None) -> Orchestrator:
    return Orchestrator(
        ollama=llm,
        registry=registry if registry is not None else _registry(),
        policy=PolicyEngine(),
    )


class _ErrorThenStreamProvider:
    """Structured call fails; plain streaming fallback yields configured text."""

    def __init__(self, stream_text: str, *, chunks: int = 2) -> None:
        self.stream_text = stream_text
        self.chunks = chunks
        self.stream_messages: list[dict[str, object]] | None = None
        self.stream_calls = 0

    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        raise RuntimeError(_STRUCTURED_UNSUPPORTED)

    async def chat_stream(self, **kwargs: Any) -> Any:
        self.stream_calls += 1
        self.stream_messages = list(kwargs["messages"])
        size = max(1, len(self.stream_text) // max(1, self.chunks))
        for start in range(0, len(self.stream_text), size):
            yield self.stream_text[start : start + size]


class _ChatOnlyProvider:
    """Structured call fails; only a plain chat method is available."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.messages: list[dict[str, object]] | None = None

    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        raise RuntimeError(_STRUCTURED_UNSUPPORTED)

    async def chat(self, **kwargs: Any) -> str:
        self.messages = list(kwargs["messages"])
        return self.reply


class _StructuredThenWouldStream:
    """Structured call returns a malformed proposal; fallback must not run."""

    def __init__(self, structured: Any, stream_text: str = "fallback used") -> None:
        self.structured = structured
        self.stream_text = stream_text
        self.stream_calls = 0

    async def chat_structured(self, **kwargs: Any) -> Any:
        del kwargs
        return self.structured

    async def chat_stream(self, **kwargs: Any) -> Any:
        del kwargs
        self.stream_calls += 1
        yield self.stream_text


class _EmptyStructuredNoFallback:
    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {"tool_calls": [], "text": "Hello there."}


def test_timeouts_are_tightened() -> None:
    assert TOOL_PROPOSAL_TIMEOUT_S == _EXPECTED_PROPOSAL_TIMEOUT_S
    assert FIRST_TOKEN_TIMEOUT_S == _EXPECTED_FIRST_TOKEN_TIMEOUT_S
    assert RETRY_ANSWER_TIMEOUT_S == _EXPECTED_RETRY_TIMEOUT_S


@pytest.mark.asyncio
async def test_structured_exception_falls_back_to_plain_stream_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logged: list[tuple[str, dict[str, object]]] = []

    def _record(component: str, event: str, **kwargs: object) -> None:
        if event == "tool_proposal_recovered":
            logged.append((event, kwargs))

    monkeypatch.setattr(orchestrator_module, "log_event", _record)
    llm = _ErrorThenStreamProvider(
        '{"tool_calls": [{"tool_id": "demo", "arguments": {"text": "hello"}}]}'
    )
    orch = _orchestrator(llm)

    proposal = await orch._request_tool_proposal([], "r1", model="m")  # noqa: SLF001

    assert proposal == {
        "tool_calls": [{"tool_id": "demo", "arguments": {"text": "hello"}}],
        "text": "",
    }
    assert llm.stream_calls == 1
    assert llm.stream_messages is not None
    instruction = str(llm.stream_messages[-1]["content"])
    assert "JSON" in instruction
    assert logged and logged[0][0] == "tool_proposal_recovered"


@pytest.mark.asyncio
async def test_fallback_recovers_pseudo_tool_text() -> None:
    llm = _ErrorThenStreamProvider('demo "hello there"')
    orch = _orchestrator(llm)

    proposal = await orch._request_tool_proposal([], "r1", model="m")  # noqa: SLF001

    assert proposal == {
        "tool_calls": [{"tool_id": "demo", "arguments": {"text": "hello there"}}],
        "text": "",
    }


@pytest.mark.asyncio
async def test_fallback_can_use_plain_chat_when_stream_missing() -> None:
    llm = _ChatOnlyProvider(
        '{"tool_id": "act", "arguments": {"script": "open gmail\\nclick #1"}}'
    )
    orch = _orchestrator(llm)

    proposal = await orch._request_tool_proposal([], "r1", model="m")  # noqa: SLF001

    assert proposal == {
        "tool_calls": [
            {"tool_id": "act", "arguments": {"script": "open gmail\nclick #1"}}
        ],
        "text": "",
    }
    assert llm.messages is not None


@pytest.mark.asyncio
async def test_fallback_recovers_act_pseudo_script() -> None:
    llm = _ErrorThenStreamProvider('act "open gmail" "click #1"')
    orch = _orchestrator(llm)

    proposal = await orch._request_tool_proposal([], "r1", model="m")  # noqa: SLF001

    assert proposal["tool_calls"] == [
        {"tool_id": "act", "arguments": {"script": "open gmail\nclick #1"}}
    ]


@pytest.mark.asyncio
async def test_fallback_plain_answer_when_no_tool_call() -> None:
    llm = _ErrorThenStreamProvider("Just a plain answer.")
    orch = _orchestrator(llm)

    proposal = await orch._request_tool_proposal([], "r1", model="m")  # noqa: SLF001

    assert proposal == {"tool_calls": [], "text": "Just a plain answer."}


@pytest.mark.asyncio
async def test_structured_missing_tool_calls_is_normalized_for_single_call() -> None:
    llm = _StructuredThenWouldStream({"tool_id": "demo", "arguments": {"text": "hi"}})
    orch = _orchestrator(llm)

    proposal = await orch._request_tool_proposal([], "r1", model="m")  # noqa: SLF001

    assert proposal == {
        "tool_calls": [{"tool_id": "demo", "arguments": {"text": "hi"}}],
        "text": "",
    }
    assert llm.stream_calls == 0


@pytest.mark.asyncio
async def test_structured_malformed_tool_call_is_recovered() -> None:
    llm = _StructuredThenWouldStream(
        {"tool_calls": [{"name": "demo", "arguments": "payload"}]}
    )
    orch = _orchestrator(llm)

    proposal = await orch._request_tool_proposal([], "r1", model="m")  # noqa: SLF001

    assert proposal == {
        "tool_calls": [{"tool_id": "demo", "arguments": {"text": "payload"}}],
        "text": "",
    }
    assert llm.stream_calls == 0


@pytest.mark.asyncio
async def test_structured_act_with_string_arguments_is_normalized() -> None:
    llm = _StructuredThenWouldStream(
        {"tool_calls": [{"tool_id": "act", "arguments": "open gmail\nclick #1"}]}
    )
    orch = _orchestrator(llm)

    proposal = await orch._request_tool_proposal([], "r1", model="m")  # noqa: SLF001

    assert proposal["tool_calls"] == [
        {"tool_id": "act", "arguments": {"script": "open gmail\nclick #1"}}
    ]


@pytest.mark.asyncio
async def test_empty_structured_without_fallback_provider_returns_cleaned_text() -> None:
    orch = _orchestrator(_EmptyStructuredNoFallback())

    proposal = await orch._request_tool_proposal([], "r1", model="m")  # noqa: SLF001

    assert proposal == {"tool_calls": [], "text": "Hello there."}


@pytest.mark.asyncio
async def test_recovered_fallback_call_executes_in_tool_loop() -> None:
    llm = _ErrorThenStreamProvider('demo "from fallback"')
    orch = _orchestrator(llm)
    turn = TurnRecord(
        request_id="r1",
        conversation_id="c1",
        user_input="echo from fallback",
        category="local_action",
    )
    events: list[AssistantEvent] = []

    should_stop, response = await orch._handle_tool_category(  # noqa: SLF001
        messages=[],
        category="local_action",
        context={},
        request_id="r1",
        conversation_id="c1",
        turn=turn,
        events=events,
        model="m",
    )

    assert should_stop is True
    assert response == "Echoed from fallback."
    assert turn.tool_results
    assert turn.tool_results[0]["tool_id"] == "demo"
    transcript_events = [event for event in events if isinstance(event, TranscriptEvent)]
    assert transcript_events
    assert transcript_events[0].text == "Echoed from fallback."


@pytest.mark.asyncio
async def test_structured_empty_text_triggers_fallback_and_recovers() -> None:
    class _EmptyThenStream:
        async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            return {"tool_calls": [], "text": ""}

        async def chat_stream(self, **kwargs: Any) -> Any:
            del kwargs
            yield '{"tool_id": "demo", "arguments": {"text": "recovered"}}'

    orch = _orchestrator(_EmptyThenStream())

    proposal = await orch._request_tool_proposal([], "r1", model="m")  # noqa: SLF001

    assert proposal["tool_calls"] == [
        {"tool_id": "demo", "arguments": {"text": "recovered"}}
    ]


@pytest.mark.asyncio
async def test_fallback_prompt_contains_compact_json_example() -> None:
    llm = _ErrorThenStreamProvider("Just a plain answer.")
    orch = _orchestrator(llm)

    await orch._request_tool_proposal([], "r1", model="m")  # noqa: SLF001

    assert llm.stream_messages is not None
    instruction = str(llm.stream_messages[-1]["content"])
    assert '{"tool_calls":[{"tool_id":"...","arguments":{...}}],"text":""}' in instruction
    assert "no markdown fences" in instruction
    assert '{"tool_calls":[],"text":"<one short spoken sentence>"}' in instruction


@pytest.mark.asyncio
async def test_structured_text_action_json_recovers_without_fallback_call() -> None:
    llm = _StructuredThenWouldStream(
        {
            "tool_calls": [],
            "text": '```json\n{"action": "demo", "args": {"text": "from text"}}\n```',
        }
    )
    orch = _orchestrator(llm)

    proposal = await orch._request_tool_proposal([], "r1", model="m")  # noqa: SLF001

    assert proposal == {
        "tool_calls": [{"tool_id": "demo", "arguments": {"text": "from text"}}],
        "text": "",
    }
    assert llm.stream_calls == 0


@pytest.mark.asyncio
async def test_fallback_recovers_fenced_action_json_tool_call() -> None:
    llm = _ErrorThenStreamProvider(
        '```json\n{"action": "demo", "args": {"text": "fallback action"}}\n```'
    )
    orch = _orchestrator(llm)

    proposal = await orch._request_tool_proposal([], "r1", model="m")  # noqa: SLF001

    assert proposal == {
        "tool_calls": [{"tool_id": "demo", "arguments": {"text": "fallback action"}}],
        "text": "",
    }
    assert llm.stream_calls == 1


@pytest.mark.asyncio
async def test_handle_tool_category_recovers_action_json_from_proposal_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = _StructuredThenWouldStream({})
    orch = _orchestrator(llm)

    async def _text_only(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        return {
            "tool_calls": [],
            "text": '```json\n{"action": "demo", "args": {"text": "late"}}\n```',
        }

    monkeypatch.setattr(orch, "_request_tool_proposal", _text_only)
    turn = TurnRecord(
        request_id="r1",
        conversation_id="c1",
        user_input="echo late",
        category="local_action",
    )
    events: list[AssistantEvent] = []

    should_stop, response = await orch._handle_tool_category(  # noqa: SLF001
        messages=[],
        category="local_action",
        context={},
        request_id="r1",
        conversation_id="c1",
        turn=turn,
        events=events,
        model="m",
    )

    assert should_stop is True
    assert response == "Echoed late."
    assert turn.tool_results[0]["tool_id"] == "demo"
    assert "{" not in response
    assert llm.stream_calls == 0


@pytest.mark.asyncio
async def test_fenced_action_json_for_open_application_executes_with_spoken_result() -> None:
    received: list[dict[str, Any]] = []

    class _OpenTool(Tool):
        def execute(self, args: dict[str, Any]) -> ToolResult:
            received.append(dict(args))
            return ToolResult(
                tool_id=self.definition.id,
                ok=True,
                result={"name": args.get("name", ""), "launched": True},
                verdict="done",
                message=None,
            )

    registry = ToolRegistry()
    registry.register(
        _OpenTool(
            ToolDefinition(
                id="open_application",
                description="launch an application",
                input_schema={
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "required": ["name"],
                    "additionalProperties": False,
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_1,
                permission_category="apps:launch",
                timeout_s=5.0,
            )
        )
    )
    llm = _StructuredThenWouldStream(
        {
            "tool_calls": [],
            "text": (
                '```json\n{"action": "open_application", '
                '"args": {"application": "Excel", "mode": "new_window"}}\n```'
            ),
        }
    )
    orch = _orchestrator(llm, registry=registry)
    turn = TurnRecord(
        request_id="r1",
        conversation_id="c1",
        user_input="open Excel",
        category="local_action",
    )
    events: list[AssistantEvent] = []

    should_stop, response = await orch._handle_tool_category(  # noqa: SLF001
        messages=[],
        category="local_action",
        context={},
        request_id="r1",
        conversation_id="c1",
        turn=turn,
        events=events,
        model="m",
    )

    assert should_stop is True
    assert response == "Opened Excel."
    assert received == [{"name": "Excel"}]
    assert turn.tool_results[0]["args"] == {"name": "Excel"}
    assert llm.stream_calls == 0
    transcripts = [event for event in events if isinstance(event, TranscriptEvent)]
    assert transcripts and "{" not in transcripts[0].text
