"""Human-like orchestrator behavior: natural date/time, artifacts, confirmation.

Hermetic: fake model providers, in-memory tool doubles, no OS/UI/network work.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

import jarvis.orchestration.orchestrator as orchestrator_module
from jarvis.orchestration.events import AssistantEvent, StreamChunkEvent, TranscriptEvent
from jarvis.orchestration.humanize import format_spoken_datetime, is_confirmation_question
from jarvis.orchestration.orchestrator import (
    CATEGORY_CONVERSATION,
    CATEGORY_LOCAL_ACTION,
    DirectIntent,
    Orchestrator,
    TurnRecord,
    _is_confirmation_followup,
    _relevant_tools,
    clean_spoken_text,
    plan_direct_intent,
    spoken_tool_success,
)
from jarvis.policy.engine import PolicyEngine, RiskLevel
from jarvis.tools.registry import (
    Tool,
    ToolDefinition,
    ToolRegistry,
    ToolResult,
    build_default_registry,
)

_EXPECTED_RETRY_CALL_COUNT = 2


def _orchestrator(
    llm: Any = None,
    registry: ToolRegistry | None = None,
) -> Orchestrator:
    return Orchestrator(
        ollama=cast(Any, llm if llm is not None else object()),
        registry=registry if registry is not None else ToolRegistry(),
        policy=PolicyEngine(),
    )


def test_clean_spoken_text_strips_tool_call_wrapper_artifacts() -> None:
    assert (
        clean_spoken_text('(tool_calls=[],"text":"It\'s Thursday, 17 December 2026, 9:34 PM.")')
        == "It's Thursday, 17 December 2026, 9:34 PM."
    )
    assert (
        clean_spoken_text("{'tool_calls': [], 'text': 'Opened Excel.'}")
        == "Opened Excel."
    )
    assert clean_spoken_text('(tool_calls=[],"text":"")') == ""
    assert clean_spoken_text("tool_calls=[]") == ""
    assert (
        clean_spoken_text(
            '{"tool_calls":[{"tool_id":"open_application","arguments":'
            '{"name":"Excel"}}],"text":"Opening Excel."}'
        )
        == "Opening Excel."
    )
    assert (
        clean_spoken_text(
            '{"tool_calls":[{"tool_id":"open_application","arguments":'
            '{"name":"Excel"}}],"text":""}'
        )
        == ""
    )
    for artifact in (
        '(tool_calls=[],"text":"Opened Excel.")',
        "{'tool_calls': [], 'text': 'Opened Excel.'}",
    ):
        spoken = clean_spoken_text(artifact)
        assert "tool_calls" not in spoken.lower()
        assert "{" not in spoken
        assert "}" not in spoken


def test_spoken_datetime_result_uses_human_format() -> None:
    raw = "2026-12-17T21:34:05+05:30"
    result = ToolResult(
        tool_id="get_current_datetime",
        ok=True,
        verdict="done",
        message=None,
        result={"local_iso": raw},
    )
    spoken = spoken_tool_success(None, result=result)
    assert spoken == format_spoken_datetime(raw)
    assert "2026-12-17T" not in spoken
    assert "+05:30" not in spoken
    assert "21:34" not in spoken
    assert "December" in spoken


class _ArtifactStreamProvider:
    def __init__(self, chunks: list[str]) -> None:
        self.chunks = chunks

    async def chat_stream(self, **kwargs: Any) -> Any:
        del kwargs
        for chunk in self.chunks:
            yield chunk


@pytest.mark.asyncio
async def test_final_transcript_strips_wrapper_artifact_while_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(orchestrator_module, "append_turn", lambda record: None)
    monkeypatch.setattr(orchestrator_module, "get_conversation", lambda cid: None)
    llm = _ArtifactStreamProvider(
        ['(tool_calls=[],"text":"Hello', ' there.")']
    )
    orch = _orchestrator(llm)

    events: list[AssistantEvent] = [
        event
        async for event in orch.run_turn(
            user_input="hello",
            conversation_id="c-artifact",
            request_id="r-artifact",
            model="m",
        )
    ]

    spoken = [
        event.text
        for event in events
        if isinstance(event, TranscriptEvent) and event.role == "assistant"
    ]
    assert spoken == ["Hello there."]
    streamed = "".join(
        event.delta for event in events if isinstance(event, StreamChunkEvent)
    )
    assert "tool_calls" not in streamed.lower()
    assert "Hello there." in streamed


@pytest.mark.asyncio
async def test_raw_tool_json_artifact_is_never_said_in_final_transcript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(orchestrator_module, "append_turn", lambda record: None)
    monkeypatch.setattr(orchestrator_module, "get_conversation", lambda cid: None)
    llm = _ArtifactStreamProvider(
        ['{"tool_calls": [], "text": "Opening Excel."}']
    )
    orch = _orchestrator(llm)

    events: list[AssistantEvent] = [
        event
        async for event in orch.run_turn(
            user_input="hello",
            conversation_id="c-artifact-json",
            request_id="r-artifact-json",
            model="m",
        )
    ]
    spoken = [
        event.text
        for event in events
        if isinstance(event, TranscriptEvent) and event.role == "assistant"
    ]
    assert len(spoken) == 1
    assert "Opening Excel." in spoken[0]
    assert "tool_calls" not in spoken[0]
    assert "{" not in spoken[0]


class _OfficeTool(Tool):
    def __init__(self, definition: ToolDefinition) -> None:
        super().__init__(definition)
        self.calls: list[dict[str, Any]] = []

    def execute(self, args: dict[str, Any]) -> ToolResult:
        self.calls.append(dict(args))
        return ToolResult(
            tool_id="office_document",
            ok=True,
            verdict="done",
            result={"workbook": "Book1", "sheet": "Pratik"},
            message="Added sheet Pratik in Book1.",
        )


def _office_definition() -> ToolDefinition:
    return ToolDefinition(
        id="office_document",
        description="edit an Excel or Word document",
        input_schema={
            "type": "object",
            "properties": {
                "app": {"type": "string"},
                "action": {"type": "string"},
                "name": {"type": "string"},
            },
            "required": ["app", "action"],
        },
        result_schema={"type": "object"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="document:write",
        timeout_s=5.0,
        group="office",
    )


def _office_registry() -> tuple[ToolRegistry, _OfficeTool]:
    tool = _OfficeTool(_office_definition())
    registry = ToolRegistry()
    registry.register(tool)
    return registry, tool


class _ConfirmingLLM:
    def __init__(self, responses: list[dict[str, Any]] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls = 0
        self.message_batches: list[list[dict[str, Any]]] = []

    async def list_models(self) -> list[str]:
        return ["m"]

    async def is_model_loaded(self, model: str | None) -> bool:
        del model
        return True

    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        self.message_batches.append([dict(message) for message in kwargs["messages"]])
        if self.responses:
            return dict(self.responses[min(self.calls - 1, len(self.responses) - 1)])
        return {
            "tool_calls": [
                {
                    "tool_id": "office_document",
                    "arguments": {
                        "app": "excel",
                        "action": "add_sheet",
                        "name": "Pratik",
                    },
                }
            ],
            "text": "",
        }

def _install_history(
    monkeypatch: pytest.MonkeyPatch,
    messages: list[tuple[str, str]],
) -> None:
    detail = SimpleNamespace(
        messages=[
            SimpleNamespace(role=role, text=text) for role, text in messages
        ]
    )
    monkeypatch.setattr(orchestrator_module, "get_conversation", lambda cid: detail)
    monkeypatch.setattr(orchestrator_module, "append_turn", lambda record: None)


@pytest.mark.asyncio
async def test_confirmation_reply_executes_action_without_asking_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_history(
        monkeypatch,
        [
            ("user", "create a sheet named Pratik in Excel"),
            (
                "assistant",
                "I can add a sheet named Pratik to your Excel workbook. "
                "Please confirm if this is correct.",
            ),
        ],
    )
    registry, tool = _office_registry()
    llm = _ConfirmingLLM()
    orch = _orchestrator(llm, registry)

    events: list[AssistantEvent] = [
        event
        async for event in orch.run_turn(
            user_input="yes",
            conversation_id="c-confirm",
            request_id="r-confirm",
            model="m",
        )
    ]

    assert tool.calls == [{"app": "excel", "action": "add_sheet", "name": "Pratik"}]
    spoken = [
        event.text
        for event in events
        if isinstance(event, TranscriptEvent) and event.role == "assistant"
    ]
    assert spoken
    assert set(spoken) == {"Added sheet Pratik in Book1."}
    final_spoken = [
        event.text
        for event in events
        if isinstance(event, TranscriptEvent)
        and event.role == "assistant"
        and event.is_final
    ]
    assert final_spoken == ["Added sheet Pratik in Book1."]
    assert all("confirm" not in text.lower() for text in spoken)

    assert llm.message_batches
    system_text = "\n".join(
        str(message.get("content", ""))
        for message in llm.message_batches[0]
        if message.get("role") == "system"
    )
    assert "The user just confirmed your previous question" in system_text
    assert "create a sheet named Pratik in Excel" in system_text
    assert "Please confirm if this is correct" in system_text
    assert "Execute the action" in system_text
    assert "Available tools" in system_text
    assert "- office_document:" in system_text


@pytest.mark.asyncio
async def test_confirmation_reply_retries_when_model_repeats_confirmation_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_history(
        monkeypatch,
        [
            ("user", "create a sheet named Pratik in Excel"),
            ("assistant", "Should I create the sheet? Please confirm if this is correct."),
        ],
    )
    registry, tool = _office_registry()
    llm = _ConfirmingLLM(
        responses=[
            {"tool_calls": [], "text": "Please confirm if this is correct."},
            {
                "tool_calls": [
                    {
                        "tool_id": "office_document",
                        "arguments": {
                            "app": "excel",
                            "action": "add_sheet",
                            "name": "Pratik",
                        },
                    }
                ],
                "text": "",
            },
        ]
    )
    orch = _orchestrator(llm, registry)

    events: list[AssistantEvent] = [
        event
        async for event in orch.run_turn(
            user_input="go ahead",
            conversation_id="c-confirm-retry",
            request_id="r-confirm-retry",
            model="m",
        )
    ]

    assert llm.calls == _EXPECTED_RETRY_CALL_COUNT
    assert tool.calls == [{"app": "excel", "action": "add_sheet", "name": "Pratik"}]
    spoken = [
        event.text
        for event in events
        if isinstance(event, TranscriptEvent) and event.role == "assistant"
    ]
    assert spoken
    assert set(spoken) == {"Added sheet Pratik in Book1."}
    assert all("please confirm" not in text.lower() for text in spoken)
    retry_messages = llm.message_batches[1]
    assert "already confirmed" in str(retry_messages[-1].get("content", "")).lower()


@pytest.mark.asyncio
async def test_confirmation_reply_never_speaks_repeated_confirmation_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_history(
        monkeypatch,
        [
            ("user", "create a sheet named Pratik in Excel"),
            ("assistant", "Please confirm if this is correct."),
        ],
    )
    registry, tool = _office_registry()

    class _StubbornLLM:
        async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            return {"tool_calls": [], "text": "Please confirm if this is correct."}

        async def chat_stream(self, **kwargs: Any) -> Any:
            del kwargs
            yield "Please confirm if this is correct."

    orch = _orchestrator(_StubbornLLM(), registry)
    events: list[AssistantEvent] = [
        event
        async for event in orch.run_turn(
            user_input="yes",
            conversation_id="c-confirm-stubborn",
            request_id="r-confirm-stubborn",
            model="m",
        )
    ]

    assert tool.calls == []
    spoken = [
        event.text
        for event in events
        if isinstance(event, TranscriptEvent) and event.role == "assistant"
    ]
    streamed = "".join(
        event.delta for event in events if isinstance(event, StreamChunkEvent)
    )
    assert spoken
    for text in (*spoken, streamed):
        assert "please confirm" not in text.lower()
        assert not is_confirmation_question(text)
    assert any("wasn't able to run that action" in text for text in spoken)


def test_confirmation_detection_requires_prior_confirmation_question() -> None:
    assert _is_confirmation_followup(
        "yes", [{"role": "assistant", "content": "Please confirm if this is correct."}]
    )
    assert _is_confirmation_followup(
        "haan", [{"role": "assistant", "content": "Shall I create the sheet?"}]
    )
    assert not _is_confirmation_followup(
        "yes", [{"role": "assistant", "content": "The capital of France is Paris."}]
    )
    assert not _is_confirmation_followup(
        "no", [{"role": "assistant", "content": "Please confirm if this is correct."}]
    )


def test_prompt_includes_natural_human_conversation_rules() -> None:
    prompt = _orchestrator()._system_prompt("conversation", {})
    for phrase in (
        "Natural conversation rules",
        "execute the tool directly",
        "Please confirm if this is correct",
        "Would you like me to",
        "Only safety-gate or policy approval flows may ask for confirmation",
        "When the user says yes, yeah, go ahead",
        "immediately perform the action instead of asking again",
        "Never write tool_calls",
        "(tool_calls=...)",
        "never loop the same sentence",
        "concise, warm, conversational",
    ):
        assert phrase in prompt, phrase


def test_relevant_tool_catalog_includes_core_human_action_tools() -> None:
    registry = build_default_registry()
    tools = registry.list_tools()

    office_ids = {
        tool.id
        for tool in _relevant_tools(tools, "open excel and add a sheet named Data")
    }
    assert {"office_document", "act"} <= office_ids

    browser_ids = {
        tool.id
        for tool in _relevant_tools(
            tools, "open youtube in the browser and scroll down"
        )
    }
    assert {"browser_control", "browse_to", "open_application", "act"} <= browser_ids

    app_ids = {tool.id for tool in _relevant_tools(tools, "open notepad")}
    assert {"open_application", "launch_app", "act"} <= app_ids

    editor_ids = {
        tool.id for tool in _relevant_tools(tools, "find main.py in VS Code")
    }
    assert {"editor_control", "open_application", "act"} <= editor_ids

    control_ids = {
        tool.id for tool in _relevant_tools(tools, "take control of my pc")
    }
    assert {
        "open_application",
        "browse_to",
        "browser_control",
        "editor_control",
        "act",
    } <= control_ids


@pytest.mark.parametrize(
    "utterance",
    [
        "add a sheet in Excel",
        "add a worksheet",
        "format range A1:B2 in Excel",
        "delete the sheet Sales",
        "list open workbooks",
        "read this webpage",
        "read this page",
        "format the worksheet",
        "list worksheets",
        "format range A1:B2",
        "clear range A1:B2",
        "delete rows 2 to 4",
        "fill cells A1:B2",
        "scroll the page down",
        "reload the page",
        "click the link",
        "search in the browser for python",
        "go to youtube in the browser",
        "select sheet Data",
        "select workbook Book2",
        "select tab 2",
        "can you add a worksheet",
    ],
)
def test_office_and_browser_requests_classify_as_local_action(utterance: str) -> None:
    assert _orchestrator()._classify(utterance) == CATEGORY_LOCAL_ACTION


@pytest.mark.parametrize(
    "utterance",
    [
        "how do I add a sheet in Excel",
        "what is a worksheet",
        "what does format range mean",
        "where can I list open workbooks",
        "which tab should I use",
        "how do I read a webpage",
        "can I delete the sheet Sales",
        "why is my workbook slow",
        "tell me about Excel sheets",
        "do you like Excel",
        "what is the best browser",
        "create a short story",
        "write a poem about the sea",
    ],
)
def test_office_and_browser_questions_stay_conversational(utterance: str) -> None:
    assert _orchestrator()._classify(utterance) == CATEGORY_CONVERSATION


@pytest.mark.parametrize(
    ("utterance", "expected"),
    [
        (
            "select sheet Data",
            DirectIntent(
                "office_document",
                {"app": "excel", "action": "select_sheet", "sheet": "Data"},
            ),
        ),
        (
            "select the sheet Sales",
            DirectIntent(
                "office_document",
                {"app": "excel", "action": "select_sheet", "sheet": "Sales"},
            ),
        ),
        (
            "select workbook Book2",
            DirectIntent(
                "office_document",
                {"app": "excel", "action": "select_workbook", "name": "Book2"},
            ),
        ),
        (
            "select tab 2",
            DirectIntent(
                "browser_control", {"action": "select_tab", "query": "2"}
            ),
        ),
        (
            "select the second tab",
            DirectIntent(
                "browser_control", {"action": "select_tab", "query": "2"}
            ),
        ),
    ],
)
def test_selection_intents_route_to_office_or_browser_not_click(
    utterance: str, expected: DirectIntent
) -> None:
    intent = plan_direct_intent(utterance)
    assert intent is not None
    assert intent.tool_id != "click_element"
    assert intent == expected


def test_selection_without_target_falls_through_instead_of_clicking() -> None:
    assert plan_direct_intent("select sheet") is None
    assert plan_direct_intent("select workbook") is None
    # Existing generic menu clicks still work.
    tab = plan_direct_intent("go to the file tab")
    assert tab is not None
    assert tab.tool_id == "click_element"
    assert tab.args == {"name": "file"}


@pytest.mark.parametrize(
    ("utterance", "expected_ids"),
    [
        (
            "read this webpage",
            {"browser_control", "browse_to", "open_application", "act"},
        ),
        (
            "open a webpage",
            {"browser_control", "browse_to", "open_application", "act"},
        ),
        ("add a worksheet", {"office_document", "act"}),
        ("format the worksheet", {"office_document", "act"}),
        ("list worksheets", {"office_document", "act"}),
        ("format range A1:B2", {"office_document", "act"}),
    ],
)
def test_catalog_hints_advertise_worksheet_and_webpage_tools(
    utterance: str, expected_ids: set[str]
) -> None:
    registry = build_default_registry()
    ids = {tool.id for tool in _relevant_tools(registry.list_tools(), utterance)}
    assert expected_ids <= ids


def test_prompt_and_guidance_teach_browser_control_actions() -> None:
    prompt = _orchestrator()._system_prompt("conversation", {})
    for phrase in (
        "browser_control",
        "read_page",
        "new_tab",
        "close_tab",
        "next_tab",
        "prev_tab",
        "reopen_tab",
        "select_tab",
        "scroll",
        "click_link",
        "search",
        "back",
        "forward",
        "reload",
        "open_url",
        "browse_to",
        '{"tool_calls":[{"tool_id":"browser_control","arguments":'
        '{"action":"read_page"}}],"text":""}',
    ):
        assert phrase in prompt, phrase


class _CatalogCaptureLLM:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        self.messages = [dict(message) for message in kwargs.get("messages", [])]
        return {"tool_calls": [], "text": "Page read."}


@pytest.mark.asyncio
async def test_browser_catalog_message_teaches_browser_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(orchestrator_module, "get_conversation", lambda cid: None)
    registry = build_default_registry()
    llm = _CatalogCaptureLLM()
    orch = _orchestrator(llm, registry)
    turn = TurnRecord(
        request_id="r-web-catalog",
        conversation_id="c-web-catalog",
        user_input="read this webpage",
        category=CATEGORY_LOCAL_ACTION,
    )
    events = [
        event
        async for event in orch._run_loop(  # noqa: SLF001
            user_input="read this webpage",
            category=CATEGORY_LOCAL_ACTION,
            context={},
            request_id="r-web-catalog",
            conversation_id="c-web-catalog",
            turn=turn,
            model="m",
        )
    ]
    del events
    catalog_message = "\n".join(
        str(message.get("content", ""))
        for message in llm.messages
        if message.get("role") == "system"
    )
    assert "- browser_control:" in catalog_message
    for phrase in (
        "browser_control for browser interaction",
        "read_page",
        "select_tab",
        "click_link",
        "open_url or browse_to for websites",
        '{"tool_calls":[{"tool_id":"browser_control","arguments":'
        '{"action":"scroll","direction":"down","amount":3}}],"text":""}',
    ):
        assert phrase in catalog_message, phrase
