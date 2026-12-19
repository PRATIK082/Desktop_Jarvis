"""Regression tests for tool-call termination and spoken-text hygiene.

Live evidence that drove these fixes:

* "open excel" executed successfully (`open_application` verdict=done, 915 ms)
  and then the turn asked the model for another step. The model re-proposed the
  same call, loop prevention rejected it, and JARVIS spoke "I did not get a
  reply from the language model" — the action had worked but the user was told
  it failed.
* The model's planning scratchpad ("I need to retry the request to hear the
  user. The conversation shows that the user is asking if I am able to hear
  them...") was spoken as the answer.
* One sentence was spoken 24 times verbatim ("So, that's what we're going to do
  next.") before the turn gave up.

Hermetic: the tool double never launches anything and no model is contacted.
"""

from __future__ import annotations

from typing import Any

import pytest

from jarvis.audio.providers import ResilientSTT
from jarvis.orchestration.events import (
    ActStateEvent,
    AssistantEvent,
    ToolResultEvent,
    TranscriptEvent,
)
from jarvis.orchestration.orchestrator import (
    _UNVERIFIED_ACTION_REPLY,
    Orchestrator,
    TurnRecord,
    _guard_completion_claim,
    clean_spoken_text,
    plan_direct_intent,
    spoken_tool_success,
)
from jarvis.policy.engine import PolicyEngine, RiskLevel
from jarvis.tools.registry import Tool, ToolDefinition, ToolRegistry, ToolResult


class _DoneTool(Tool):
    """Test double for a launch that really happened (never touches the OS)."""

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"launched": True},
            verdict="done",
            message="Excel launched and verified running",
        )


class _RepeatingProposal:
    """Model stub that proposes the same call every time it is asked."""

    def __init__(self) -> None:
        self.calls = 0

    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        self.calls += 1
        return {
            "tool_calls": [{"tool_id": "open_application", "arguments": {"name": "excel"}}],
            "text": "",
        }


def _definition() -> ToolDefinition:
    return ToolDefinition(
        id="open_application",
        description="launch an allowlisted application",
        input_schema={"type": "object", "properties": {}},
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_1,
        permission_category="apps:launch",
        timeout_s=5.0,
    )


def _turn() -> TurnRecord:
    return TurnRecord(
        request_id="r1",
        conversation_id="c1",
        user_input="open excel",
        category="local_action",
    )


@pytest.mark.asyncio
async def test_done_tool_answers_without_a_second_model_round() -> None:
    """A verified success must be spoken, not fed back for another proposal."""
    llm = _RepeatingProposal()
    registry = ToolRegistry()
    registry.register(_DoneTool(_definition()))
    orchestrator = Orchestrator(ollama=llm, registry=registry, policy=PolicyEngine())

    events: list[AssistantEvent] = []
    should_stop, response = await orchestrator._handle_tool_category(  # noqa: SLF001
        messages=[],
        category="local_action",
        context={},
        request_id="r1",
        conversation_id="c1",
        turn=_turn(),
        events=events,
        model="m",
    )

    assert should_stop is True
    assert response == "Excel launched and verified running."
    assert "did not get a reply" not in response
    assert llm.calls == 1
    spoken = [event.text for event in events if isinstance(event, TranscriptEvent)]
    assert spoken == ["Excel launched and verified running."]


def test_planning_scratchpad_is_not_spoken() -> None:
    text = (
        "I need to retry the request to hear the user. The conversation shows "
        "that the user is asking if I am able to hear them and if I can hear "
        "them. I should now attempt to listen again."
    )
    assert clean_spoken_text(text) == ""


def test_verbatim_repetition_is_not_spoken() -> None:
    """A sentence repeated 3+ times is a loop, not an answer."""
    assert clean_spoken_text("So, that's what we're going to do next. " * 24) == ""


def test_spoken_tool_success_reads_as_a_sentence() -> None:
    assert spoken_tool_success("Excel launched and verified running") == (
        "Excel launched and verified running."
    )
    assert spoken_tool_success("") == "Done."
    assert spoken_tool_success(None) == "Done."


def test_spoken_tool_success_summarizes_structured_news_result() -> None:
    result = ToolResult(
        tool_id="get_top_news",
        ok=True,
        verdict="done",
        message=None,
        result={
            "items": [
                {"title": "India markets rally", "source": "Wire"},
                {"title": "Monsoon update", "source": "Desk"},
            ],
            "count": 2,
            "query": "India",
        },
    )

    spoken = spoken_tool_success(None, result=result)

    assert "India markets rally" in spoken
    assert "Monsoon update" in spoken
    assert "2" in spoken
    assert "India" in spoken
    assert spoken != "Done."


def test_spoken_tool_success_summarizes_opened_app_and_annotations() -> None:
    opened = ToolResult(
        tool_id="open_application",
        ok=True,
        verdict="done",
        message="Done.",
        result={
            "name": "Excel",
            "launched": True,
            "path": r"C:\Program Files\Microsoft Office\EXCEL.EXE",
        },
    )
    spoken_open = spoken_tool_success(opened.message, result=opened)
    assert "Opened Excel" in spoken_open
    assert "EXCEL.EXE" in spoken_open

    annotated = ToolResult(
        tool_id="act",
        ok=True,
        verdict="done",
        message=None,
        result={"annotations": [{"kind": "circle", "text": "OK button"}]},
    )
    spoken_annotation = spoken_tool_success(None, result=annotated)
    assert "annotation" in spoken_annotation.lower()
    assert "OK button" in spoken_annotation


_LEGACY_TOOL_MESSAGE_CAP = 200


def test_news_success_message_is_not_truncated_at_200_chars() -> None:
    headlines = "; ".join(f"Headline item number {index}" for index in range(20))
    spoken = spoken_tool_success(f"Here are the top headlines: {headlines}")
    assert len(spoken) > _LEGACY_TOOL_MESSAGE_CAP
    assert spoken.endswith(("…", "."))


class _NewsTool(Tool):
    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            verdict="done",
            message=None,
            result={
                "items": [
                    {"title": "India markets rally", "source": "Wire"},
                    {"title": "Monsoon update", "source": "Desk"},
                ],
                "count": 2,
                "query": "India",
            },
        )


class _NewsProposal:
    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {
            "tool_calls": [
                {"tool_id": "get_top_news", "arguments": {"query": "India", "limit": 2}}
            ],
            "text": "",
        }


@pytest.mark.asyncio
async def test_news_tool_result_is_spoken_with_headlines_not_generic_done() -> None:
    registry = ToolRegistry()
    registry.register(
        _NewsTool(
            ToolDefinition(
                id="get_top_news",
                description="fetch top news",
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                    "required": ["query"],
                },
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_1,
                permission_category="web",
                timeout_s=5.0,
            )
        )
    )
    orchestrator = Orchestrator(ollama=_NewsProposal(), registry=registry, policy=PolicyEngine())
    events: list[AssistantEvent] = []
    should_stop, response = await orchestrator._handle_tool_category(  # noqa: SLF001
        messages=[],
        category="local_action",
        context={},
        request_id="r-news",
        conversation_id="c1",
        turn=_turn(),
        events=events,
        model="m",
    )

    assert should_stop is True
    assert response != "Done."
    assert "India markets rally" in response
    assert "Monsoon update" in response
    assert "{" not in response
    result_events = [event for event in events if isinstance(event, ToolResultEvent)]
    assert result_events and result_events[0].tool_id == "get_top_news"
    transcript = [event.text for event in events if isinstance(event, TranscriptEvent)]
    assert transcript == [response]


_FENCED_NEWS_ACTION_JSON = (
    '```json\n{"action": "get_top_news", "args": {"query": "India", "limit": 10}}\n```'
)


class _JsonOnlyProvider:
    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {"tool_calls": [], "text": _FENCED_NEWS_ACTION_JSON}

    async def chat_stream(self, **kwargs: Any) -> Any:
        del kwargs
        yield _FENCED_NEWS_ACTION_JSON


@pytest.mark.asyncio
async def test_streamed_fenced_tool_json_never_reaches_final_transcript() -> None:
    orchestrator = Orchestrator(
        ollama=_JsonOnlyProvider(), registry=ToolRegistry(), policy=PolicyEngine()
    )
    turn = _turn()
    events = [
        event
        async for event in orchestrator._run_loop(  # noqa: SLF001
            user_input="top 10 news of India today",
            category="local_action",
            context={},
            request_id="r-json",
            conversation_id="c1",
            turn=turn,
            model="qwen2.5:3b",
        )
    ]
    spoken_chunks = "".join(
        getattr(event, "delta", "") for event in events if event.type == "stream_chunk"
    )
    assert "{" not in turn.final_response
    assert "action" not in turn.final_response.lower()
    assert "{" not in spoken_chunks
    assert spoken_chunks.strip()


class _CountingProvider:
    def __init__(self, result: bool) -> None:
        self.result = result
        self.warm_calls = 0

    async def warm_up(self) -> bool:
        self.warm_calls += 1
        return self.result


@pytest.mark.asyncio
async def test_resilient_warm_up_stops_at_the_first_working_provider() -> None:
    """Warming every provider loaded lfm3-audio for 28.7s despite OpenWhispr STT."""
    first = _CountingProvider(True)
    second = _CountingProvider(True)
    assert await ResilientSTT([first, second]).warm_up() is True
    assert first.warm_calls == 1
    assert second.warm_calls == 0


@pytest.mark.asyncio
async def test_resilient_warm_up_falls_through_when_the_first_provider_fails() -> None:
    broken = _CountingProvider(False)
    working = _CountingProvider(True)
    assert await ResilientSTT([broken, working]).warm_up() is True
    assert broken.warm_calls == 1
    assert working.warm_calls == 1


class _ScratchpadThenAnswer:
    """Model stub that answers a tool category with a reasoning trace."""

    async def list_models(self) -> list[str]:
        return ["qwen2.5:3b"]

    async def is_model_loaded(self, model: str | None) -> bool:
        del model
        return True

    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {
            "tool_calls": [],
            "text": (
                "The conversation shows that the user is asking to open an "
                "Excel sheet. I should now attempt to listen again."
            ),
        }

    async def chat_stream(self, **kwargs: Any) -> Any:
        del kwargs
        yield "I could not find an open Excel window."


@pytest.mark.asyncio
async def test_scratchpad_proposal_falls_through_to_a_real_answer() -> None:
    """A text-only proposal is model output and must pass the same guard.

    Live evidence: "Open excel seat." was answered with "The conversation shows
    that you asked to open an Excel sheet. I should now attempt to listen
    again." spoken aloud, because this path skipped clean_spoken_text.
    """
    orchestrator = Orchestrator(
        ollama=_ScratchpadThenAnswer(), registry=ToolRegistry(), policy=PolicyEngine()
    )
    turn = _turn()
    events = [
        event
        async for event in orchestrator._run_loop(  # noqa: SLF001
            user_input="open excel sheet",
            category="local_action",
            context={},
            request_id="r1",
            conversation_id="c1",
            turn=turn,
            model="qwen2.5:3b",
        )
    ]
    del events
    assert turn.final_response == "I could not find an open Excel window."
    assert "conversation shows" not in turn.final_response


def test_generic_app_launch_is_planned_without_the_model() -> None:
    """Launching a spoken app name must not depend on a hardcoded allowlist."""
    for spoken, expected in (
        ("open excel", "excel"),
        ("Open excel sheet", "excel"),
        ("please launch notepad", "notepad"),
        ("bring up task manager", "task manager"),
        ("open word", "word"),
    ):
        intent = plan_direct_intent(spoken)
        assert intent is not None, spoken
        assert intent.tool_id == "launch_app"
        assert intent.args["name"] == expected


def test_plain_speech_is_not_mistaken_for_an_app_launch() -> None:
    assert plan_direct_intent("tell me a joke") is None
    assert plan_direct_intent("close excel") is None


def test_a_fake_tool_call_written_as_text_is_never_spoken() -> None:
    """The model cannot reach a tool sometimes and writes the call out instead."""
    spoken = clean_spoken_text(
        'Let me check that for you. ```json\n{ "verdict": "started" }\n```'
    )
    assert spoken == ""

    inline = clean_spoken_text('I will open it. {"tool_calls": [{"id": "open_url"}]}')
    assert inline == ""

    # Action/args tool JSON from the live bug report is never spoken either.
    fenced_action = clean_spoken_text(
        '```json\n{"action": "get_top_news", "args": {"query": "India", "limit": 10}}\n```'
    )
    assert fenced_action == ""
    assert clean_spoken_text('{"action": "open_application", "args": {"name": "Excel"}}') == ""
    assert (
        clean_spoken_text(
            'I will do that. ```json\n{"action": "open_application", "args": {}}\n```'
        )
        == ""
    )

    # An ordinary answer that merely mentions a word is untouched.
    assert clean_spoken_text("The verdict was not guilty.") != ""


def test_clean_spoken_text_preserves_ordinary_code_fences() -> None:
    python_answer = (
        "Here is the helper:\n"
        "```python\n"
        "def add(a, b):\n"
        "    return a + b\n"
        "```"
    )
    assert clean_spoken_text(python_answer) == python_answer

    json_example = 'Use this payload:\n```json\n{"key": "value"}\n```'
    assert clean_spoken_text(json_example) == json_example

    named_payload = 'Example data:\n```json\n{"name": "Alice", "age": 30}\n```'
    assert clean_spoken_text(named_payload) == named_payload


def test_a_claimed_action_that_never_ran_is_replaced_with_the_truth() -> None:
    """The model said it had searched YouTube while no tool ever ran."""
    turn = _turn()
    spoken = _guard_completion_claim(
        turn, "I have already searched for AI learning videos on YouTube.", "r1"
    )
    assert spoken == _UNVERIFIED_ACTION_REPLY
    assert turn.final_response == _UNVERIFIED_ACTION_REPLY


def test_a_real_tool_result_keeps_its_reply() -> None:
    turn = _turn()
    turn.tool_results.append({"tool_id": "browse_to", "ok": True, "verdict": "done"})
    text = "Searched youtube.com in the window you already had open."
    assert _guard_completion_claim(turn, text, "r1") == text


def test_ordinary_speech_is_not_mistaken_for_a_claim() -> None:
    assert (
        _guard_completion_claim(_turn(), "The verdict was not guilty.", "r1")
        == "The verdict was not guilty."
    )


class _FailedActTool(Tool):
    payload: dict[str, Any] = {
        "ok": False,
        "mode": "background",
        "outcomes": [
            {
                "line": 1,
                "raw": "move 1 2",
                "verb": "move",
                "status": "blocked",
                "message": "Pointer actions are blocked in background mode.",
            }
        ],
        "annotations": [],
        "pending": None,
    }

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        return ToolResult(
            tool_id=self.definition.id,
            ok=False,
            result=dict(self.payload),
            error_code="act_blocked",
            message="Background mode: 1 action blocked",
            verdict="failed",
        )


class _ActProposal:
    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {
            "tool_calls": [{"tool_id": "act", "arguments": {"script": "move 1 2"}}],
            "text": "",
        }


@pytest.mark.asyncio
async def test_failed_act_tool_result_is_forwarded_to_ui() -> None:
    """A failed act run still carries structured outcomes the UI must render."""
    registry = ToolRegistry()
    registry.register(
        _FailedActTool(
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
    orchestrator = Orchestrator(
        ollama=_ActProposal(), registry=registry, policy=PolicyEngine()
    )
    events: list[AssistantEvent] = []
    await orchestrator._handle_tool_category(  # noqa: SLF001
        messages=[],
        category="local_action",
        context={},
        request_id="r-act",
        conversation_id="c1",
        turn=_turn(),
        events=events,
        model="m",
    )
    result_events = [event for event in events if isinstance(event, ToolResultEvent)]
    assert len(result_events) == 1
    assert result_events[0].success is False
    assert result_events[0].verdict == "failed"
    assert result_events[0].result == _FailedActTool.payload
    state_events = [event for event in events if isinstance(event, ActStateEvent)]
    assert len(state_events) == 1
    assert state_events[0].request_id == "r-act"
    assert state_events[0].conversation_id == "c1"
    assert state_events[0].mode in {"drive", "dry_run", "background", "guide"}
    result_index = events.index(result_events[0])
    state_index = events.index(state_events[0])
    assert state_index > result_index


class _PendingActTool(Tool):
    payload: dict[str, Any] = {
        "ok": True,
        "mode": "drive",
        "outcomes": [
            {
                "line": 1,
                "raw": 'delete "notes.txt"',
                "verb": "delete",
                "status": "awaiting_confirmation",
                "message": "needs confirmation",
            }
        ],
        "annotations": [],
        "pending": {
            "id": "p1",
            "command_line": 1,
            "command_raw": 'delete "notes.txt"',
            "reason": "destructive action",
            "expires_at": 1234567890.0,
            "ttl_s": 30.0,
        },
    }

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result=dict(self.payload),
            message="Confirmation required for line 1",
            verdict="ask",
        )


class _ActOnlyProposal:
    def __init__(self, script: str) -> None:
        self.script = script

    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {
            "tool_calls": [{"tool_id": "act", "arguments": {"script": self.script}}],
            "text": "",
        }


def _act_definition() -> ToolDefinition:
    return ToolDefinition(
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
        group="core",
    )


@pytest.mark.asyncio
async def test_pending_act_result_asks_for_voice_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakePendingService:
        def state(self) -> dict[str, Any]:
            return {
                "mode": "drive",
                "pending": dict(_PendingActTool.payload["pending"]),
                "tasks": [],
                "notes": [],
            }

    monkeypatch.setattr(
        "jarvis.act.service.get_act_service", _FakePendingService, raising=False
    )
    registry = ToolRegistry()
    registry.register(_PendingActTool(_act_definition()))
    orchestrator = Orchestrator(
        ollama=_ActOnlyProposal('delete "notes.txt"'),
        registry=registry,
        policy=PolicyEngine(),
    )
    events: list[AssistantEvent] = []
    should_stop, response = await orchestrator._handle_tool_category(  # noqa: SLF001
        messages=[],
        category="local_action",
        context={},
        request_id="r-pending",
        conversation_id="c1",
        turn=_turn(),
        events=events,
        model="m",
    )
    assert should_stop is True
    assert "confirm" in response.lower()
    assert "cancel" in response.lower()
    assert 'delete "notes.txt"' in response
    state_events = [event for event in events if isinstance(event, ActStateEvent)]
    assert len(state_events) == 1
    assert state_events[0].pending is not None
    assert state_events[0].pending.get("id") == "p1"


@pytest.mark.asyncio
async def test_act_execution_emits_service_state_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeService:
        def state(self) -> dict[str, Any]:
            return {
                "mode": "guide",
                "pending": None,
                "tasks": [{"title": "demo", "status": "open", "active": True}],
                "notes": ["note one"],
            }

    monkeypatch.setattr(
        "jarvis.act.service.get_act_service", _FakeService, raising=False
    )
    registry = ToolRegistry()
    registry.register(
        _DoneTool(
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
    orchestrator = Orchestrator(
        ollama=_ActOnlyProposal("say done"), registry=registry, policy=PolicyEngine()
    )
    events: list[AssistantEvent] = []
    await orchestrator._handle_tool_category(  # noqa: SLF001
        messages=[],
        category="local_action",
        context={},
        request_id="r-state",
        conversation_id="c-state",
        turn=_turn(),
        events=events,
        model="m",
    )
    state_events = [event for event in events if isinstance(event, ActStateEvent)]
    assert len(state_events) == 1
    event = state_events[0]
    assert event.mode == "guide"
    assert event.pending is None
    assert event.tasks == [{"title": "demo", "status": "open", "active": True}]
    assert event.notes == ["note one"]
    assert event.request_id == "r-state"
    assert event.conversation_id == "c-state"
