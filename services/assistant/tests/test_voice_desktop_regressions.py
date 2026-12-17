"""Hermetic voice-desktop regression tests for qwen2.5:3b-shaped output.

These tests reproduce the user's bug report end to end at the orchestrator
boundary: the local model emits a fenced JSON tool call as *text* instead of a
structured proposal, and the assistant must recover and execute the tool
without ever speaking JSON fences. Every tool execution is a recording stub
backed by the real registered tool definition (so schema/policy drift is
caught), and no real OS, browser, editor or network action ever runs.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from jarvis.orchestration.events import (
    AssistantEvent,
    ToolProposalEvent,
    ToolResultEvent,
    TranscriptEvent,
)
from jarvis.orchestration.orchestrator import (
    ApprovalDecision,
    Orchestrator,
    TurnRecord,
)
from jarvis.policy.engine import PolicyEngine, RiskLevel
from jarvis.tools.registry import (
    Tool,
    ToolDefinition,
    ToolRegistry,
    ToolResult,
    build_default_registry,
)

_STRUCTURED_UNSUPPORTED = "structured output unsupported"
_MODEL = "qwen2.5:3b"
_TOP_NEWS_LIMIT = 10

_FENCED_GET_TOP_NEWS = '```json\n{"action":"get_top_news","args":{"query":"India","limit":10}}\n```'
_FENCED_OPEN_EXCEL = (
    '```json\n{"action":"open_application","args":{"application":"Excel","mode":"new_window"}}\n```'
)

_EDITOR_CONTROL_FALLBACK = ToolDefinition(
    id="editor_control",
    description=(
        "Control the active editor/IDE: open files, quick-open a file, find "
        "text, switch tabs, save, new file, run command."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "open_file",
                    "quick_open",
                    "find_text",
                    "switch_tab",
                    "save",
                    "new_file",
                    "close_tab",
                    "run_command",
                ],
            },
            "path": {"type": "string"},
            "query": {"type": "string"},
            "text": {"type": "string"},
            "title": {"type": "string"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    result_schema={"type": "object"},
    risk_level=RiskLevel.LEVEL_2,
    permission_category="input:control",
    timeout_s=30.0,
)


class _FencedStructuredLLM:
    """Structured call returns the tool call as text instead of tool_calls."""

    def __init__(self, text: str, *, fallback_stream_text: str = "") -> None:
        self.text = text
        self.fallback_stream_text = fallback_stream_text
        self.structured_calls = 0
        self.stream_calls = 0

    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        self.structured_calls += 1
        return {"tool_calls": [], "text": self.text}

    async def chat_stream(self, **kwargs: Any) -> AsyncIterator[str]:
        del kwargs
        self.stream_calls += 1
        if self.fallback_stream_text:
            yield self.fallback_stream_text


class _FencedFallbackStreamLLM:
    """Structured call fails; the plain streaming fallback emits fenced JSON."""

    def __init__(self, stream_text: str) -> None:
        self.stream_text = stream_text
        self.structured_calls = 0
        self.stream_calls = 0

    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        self.structured_calls += 1
        raise RuntimeError(_STRUCTURED_UNSUPPORTED)

    async def chat_stream(self, **kwargs: Any) -> AsyncIterator[str]:
        del kwargs
        self.stream_calls += 1
        yield self.stream_text


class _RecordingTool(Tool):
    """Records args and returns a canned verified success; never touches OS."""

    def __init__(
        self,
        definition: ToolDefinition,
        *,
        message: str,
        result: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(definition)
        self.calls: list[dict[str, Any]] = []
        self._message = message
        self._result = dict(result or {})

    def execute(self, args: dict[str, Any]) -> ToolResult:
        self.calls.append(dict(args))
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result=dict(self._result),
            message=self._message,
            verdict="done",
        )


def _definition_for(tool_id: str) -> ToolDefinition:
    """Use the real registry definition when registered, else the contract."""
    tool = build_default_registry().get(tool_id)
    if tool is not None:
        return tool.definition
    if tool_id == "editor_control":
        return _EDITOR_CONTROL_FALLBACK
    pytest.fail(f"tool {tool_id!r} is not registered in build_default_registry()")


def _recording_registry(
    specs: dict[str, tuple[str, dict[str, Any] | None]],
) -> tuple[ToolRegistry, dict[str, _RecordingTool]]:
    registry = ToolRegistry()
    tools: dict[str, _RecordingTool] = {}
    for tool_id, (message, result) in specs.items():
        tool = _RecordingTool(
            _definition_for(tool_id),
            message=message,
            result=result,
        )
        registry.register(tool)
        tools[tool_id] = tool
    return registry, tools


def _orchestrator(
    monkeypatch: pytest.MonkeyPatch,
    llm: Any,
    registry: ToolRegistry,
) -> Orchestrator:
    orchestrator = Orchestrator(ollama=llm, registry=registry, policy=PolicyEngine())

    async def _reject_approval(request_id: str) -> ApprovalDecision:
        message = f"unexpected approval card for benign voice command: {request_id}"
        raise AssertionError(message)

    monkeypatch.setattr(orchestrator, "_await_approval", _reject_approval)
    return orchestrator


async def _handle_voice_command(
    orchestrator: Orchestrator,
    user_input: str,
) -> tuple[bool, str, list[AssistantEvent], TurnRecord]:
    turn = TurnRecord(
        request_id="r-voice",
        conversation_id="c-voice",
        user_input=user_input,
        category="local_action",
    )
    events: list[AssistantEvent] = []
    should_stop, response = await orchestrator._handle_tool_category(  # noqa: SLF001
        messages=[],
        category="local_action",
        context={},
        request_id="r-voice",
        conversation_id="c-voice",
        turn=turn,
        events=events,
        model=_MODEL,
    )
    return should_stop, response, events, turn


def _assert_clean_spoken(
    response: str,
    events: list[AssistantEvent],
) -> None:
    assert response
    spoken = [event.text for event in events if isinstance(event, TranscriptEvent)]
    assert spoken
    for text in [response, *spoken]:
        assert "```" not in text
        assert '"action"' not in text
        assert '"tool_calls"' not in text
        assert '"args"' not in text


def _assert_done_tool_result(
    events: list[AssistantEvent],
    tool_id: str,
) -> ToolResultEvent:
    result_events = [event for event in events if isinstance(event, ToolResultEvent)]
    assert len(result_events) == 1
    event = result_events[0]
    assert event.tool_id == tool_id
    assert event.success is True
    assert event.verdict == "done"
    assert event.request_id == "r-voice"
    assert not [event for event in events if isinstance(event, ToolProposalEvent)]
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["structured_text", "fallback_stream"])
async def test_fenced_get_top_news_json_is_recovered_and_headlines_are_spoken(
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    llm: Any
    if source == "structured_text":
        llm = _FencedStructuredLLM(
            _FENCED_GET_TOP_NEWS,
            fallback_stream_text="Sorry, I could not fetch the news.",
        )
    else:
        llm = _FencedFallbackStreamLLM(_FENCED_GET_TOP_NEWS)
    headline = "India launches lunar mission"
    message = f"Top news for India: {headline}; Markets rally in Mumbai"
    payload = {
        "query": "India",
        "count": 1,
        "items": [
            {
                "title": headline,
                "source": "Example News",
                "link": "https://example.invalid/1",
            }
        ],
    }
    registry, tools = _recording_registry({"get_top_news": (message, payload)})
    orchestrator = _orchestrator(monkeypatch, llm, registry)

    should_stop, response, events, turn = await _handle_voice_command(
        orchestrator,
        "Can you fetch the top 10 news of India today?",
    )

    assert should_stop is True
    assert len(tools["get_top_news"].calls) == 1
    called_args = tools["get_top_news"].calls[0]
    assert called_args["query"] == "India"
    assert called_args["limit"] == _TOP_NEWS_LIMIT
    assert headline in response
    _assert_clean_spoken(response, events)
    result_event = _assert_done_tool_result(events, "get_top_news")
    assert result_event.result is not None
    assert result_event.result["items"][0]["title"] == headline
    assert turn.tool_results
    assert turn.tool_results[0]["tool_id"] == "get_top_news"


@pytest.mark.asyncio
async def test_action_json_open_excel_is_recovered_with_model_shaped_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = _FencedStructuredLLM(
        _FENCED_OPEN_EXCEL,
        fallback_stream_text="Do you want me to open Excel?",
    )
    registry, tools = _recording_registry(
        {
            "open_application": (
                "Excel opened in a new window",
                {"launched": True, "application": "Excel"},
            )
        }
    )
    orchestrator = _orchestrator(monkeypatch, llm, registry)

    should_stop, response, events, turn = await _handle_voice_command(
        orchestrator,
        "open the Excel sheet",
    )

    assert should_stop is True
    assert len(tools["open_application"].calls) == 1
    called_args = tools["open_application"].calls[0]
    app_name = called_args.get("application") or called_args.get("name")
    assert isinstance(app_name, str)
    assert app_name.lower() == "excel"
    mode = called_args.get("mode")
    assert mode in (None, "new_window")
    assert "excel" in response.lower()
    _assert_clean_spoken(response, events)
    _assert_done_tool_result(events, "open_application")
    assert turn.tool_results
    assert turn.tool_results[0]["tool_id"] == "open_application"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "host"),
    [
        (
            "https://www.youtube.com/results?search_query=python",
            "youtube.com",
        ),
        (
            "https://www.google.com/search?q=python+tutorial",
            "google.com",
        ),
        (
            "https://www.bing.com/search?q=python+tutorial",
            "bing.com",
        ),
    ],
)
async def test_browse_to_action_json_is_recovered_and_no_json_is_spoken(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    host: str,
) -> None:
    payload = json.dumps({"action": "browse_to", "args": {"url": url}})
    llm = _FencedStructuredLLM(
        f"```json\n{payload}\n```",
        fallback_stream_text="I could not open the browser.",
    )
    registry, tools = _recording_registry(
        {"browse_to": (f"Searched {host} in the window you already had open", {"url": url})}
    )
    orchestrator = _orchestrator(monkeypatch, llm, registry)

    should_stop, response, events, turn = await _handle_voice_command(
        orchestrator,
        f"search {host} for python",
    )

    assert should_stop is True
    assert tools["browse_to"].calls == [{"url": url}]
    assert host in response.lower()
    _assert_clean_spoken(response, events)
    _assert_done_tool_result(events, "browse_to")
    assert turn.tool_results
    assert turn.tool_results[0]["tool_id"] == "browse_to"


@pytest.mark.asyncio
async def test_web_search_action_json_is_recovered_and_no_json_is_spoken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = json.dumps({"action": "web_search", "args": {"query": "python tutorial"}})
    llm = _FencedStructuredLLM(
        f"```json\n{payload}\n```",
        fallback_stream_text="I could not search the web.",
    )
    registry, tools = _recording_registry(
        {
            "web_search": (
                "Searched the web for python tutorial",
                {"query": "python tutorial", "results": []},
            )
        }
    )
    orchestrator = _orchestrator(monkeypatch, llm, registry)

    should_stop, response, events, turn = await _handle_voice_command(
        orchestrator,
        "search the web for python tutorial",
    )

    assert should_stop is True
    assert tools["web_search"].calls == [{"query": "python tutorial"}]
    assert "python tutorial" in response.lower()
    _assert_clean_spoken(response, events)
    _assert_done_tool_result(events, "web_search")
    assert turn.tool_results
    assert turn.tool_results[0]["tool_id"] == "web_search"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("editor_args", "message"),
    [
        (
            {"action": "quick_open", "path": "src/jarvis/orchestrator.py"},
            "Quick-opened src/jarvis/orchestrator.py in the editor",
        ),
        (
            {"action": "find_text", "text": "clean_spoken_text"},
            "Found clean_spoken_text in the active editor",
        ),
        (
            {"action": "switch_tab", "title": "orchestrator.py"},
            "Switched to the orchestrator.py tab",
        ),
    ],
)
async def test_editor_control_action_json_runs_requested_command(
    monkeypatch: pytest.MonkeyPatch,
    editor_args: dict[str, Any],
    message: str,
) -> None:
    payload = json.dumps({"action": "editor_control", "args": editor_args})
    llm = _FencedStructuredLLM(
        f"```json\n{payload}\n```",
        fallback_stream_text="I could not control the editor.",
    )
    registry, tools = _recording_registry(
        {
            "editor_control": (
                message,
                {"action": editor_args["action"], "ok": True},
            )
        }
    )
    orchestrator = _orchestrator(monkeypatch, llm, registry)

    should_stop, response, events, turn = await _handle_voice_command(
        orchestrator,
        f"in VS Code {editor_args['action']}",
    )

    assert should_stop is True
    assert tools["editor_control"].calls == [editor_args]
    assert message in response
    _assert_clean_spoken(response, events)
    result_event = _assert_done_tool_result(events, "editor_control")
    assert result_event.result is not None
    assert result_event.result["action"] == editor_args["action"]
    assert turn.tool_results
    assert turn.tool_results[0]["tool_id"] == "editor_control"
