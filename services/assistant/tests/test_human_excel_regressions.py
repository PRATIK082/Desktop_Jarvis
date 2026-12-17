"""End-to-end regressions for human-like replies and Excel/browser continuity.

Hermetic: every model is a deterministic in-memory stub, the Office
PowerShell script is replaced with a recording fake, and BrowserControl
execution is stubbed where a real OS action would otherwise be attempted.
No real UI, COM, browser, network or filesystem side effect happens here.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

import jarvis.orchestration.orchestrator as orchestrator_module
import jarvis.tools.registry as registry_module
import jarvis.tools.win.browser as browser_mod
from jarvis.orchestration.events import (
    AssistantErrorEvent,
    StreamChunkEvent,
    ToolResultEvent,
    TranscriptEvent,
)
from jarvis.orchestration.humanize import (
    format_spoken_datetime,
    humanize_reply,
    is_confirmation_question,
    is_confirmation_utterance,
    strip_model_artifacts,
)
from jarvis.orchestration.orchestrator import (
    CATEGORY_LOCAL_ACTION,
    DirectIntent,
    Orchestrator,
    TurnRecord,
    _relevant_tools,
    clean_spoken_text,
    format_direct_result,
)
from jarvis.policy.engine import PolicyDecision, PolicyEngine, RiskLevel
from jarvis.tools.registry import (
    Tool,
    ToolDefinition,
    ToolRegistry,
    ToolResult,
    build_default_registry,
)
from jarvis.tools.win import browser_actions
from jarvis.tools.win.browser_actions import BrowserControl

_ISO_DATETIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]?\d{2}:\d{2}")
_BROWSER_TIMEOUT_S = 30.0
_OFFICE_ALLOWED_KEYS = {
    "app",
    "action",
    "name",
    "sheet",
    "cell",
    "range",
    "chart_type",
    "title",
    "text",
    "rows",
    "values",
    "save",
    "keep",
    "bold",
    "number_format",
    "fill_color",
    "font_color",
    "row",
    "count",
}
_EXCEL_ACTIONS = {
    "new_workbook",
    "add_sheet",
    "write_cells",
    "add_chart",
    "sample_chart",
    "new_document",
    "write_text",
    "list_workbooks",
    "select_workbook",
    "list_sheets",
    "select_sheet",
    "close_workbook",
    "close_other_workbooks",
    "delete_sheet",
    "clear_range",
    "delete_rows",
    "format_range",
}
_BROWSER_ACTIONS = {
    "new_tab",
    "close_tab",
    "next_tab",
    "prev_tab",
    "reopen_tab",
    "back",
    "forward",
    "reload",
    "scroll",
    "click_link",
    "read_page",
    "select_tab",
    "search",
    "open_url",
}
_CONFIRMATION_QUESTION = "Please confirm if this is correct."
# Guidance a fixed follow-up prompt adds after the user confirms. Kept broad
# enough to cover wording differences while ignoring the old baseline prompt
# (which only mentions "confirm or cancel" / "never self-confirm").
_CONFIRMATION_FOLLOWUP_RE = re.compile(
    r"already\s+(?:confirmed|approved)"
    r"|(?:user|they)\s+(?:said\s+yes|confirmed|approved|agreed)"
    r"|confirmation\s+(?:received|given|confirmed)"
    r"|(?:do\s+not|don'?t|never)\s+(?:ask|repeat)[^.\n]{0,60}confirm"
    r"|without\s+asking[^.\n]{0,30}confirm"
    r"|(?:execute|perform|run|carry out)[^.\n]{0,40}(?:immediately|right now|\bnow\b)"
    r"|after\s+(?:the\s+)?user\s+(?:says|said)\s+(?:yes|confirm|go ahead)"
    r"|go\s+ahead[^.\n]{0,40}(?:execute|perform|run|do it)",
    re.IGNORECASE,
)


# ── helpers ───────────────────────────────────────────────────────────────


def _offline(monkeypatch: pytest.MonkeyPatch, history: Any = None) -> None:
    monkeypatch.setattr(orchestrator_module, "append_turn", lambda record: None)
    monkeypatch.setattr(
        orchestrator_module,
        "get_conversation",
        lambda conversation_id: history,
    )


def _assistant_texts(events: list[Any]) -> list[str]:
    return [
        event.text
        for event in events
        if isinstance(event, TranscriptEvent) and event.role == "assistant" and event.text
    ]


def _streamed_text(events: list[Any]) -> str:
    return "".join(event.delta for event in events if isinstance(event, StreamChunkEvent))


def _assert_no_raw_tool_wrapper(text: str) -> None:
    lowered = text.lower()
    assert "tool_calls" not in lowered
    assert "tool_calls=" not in lowered
    assert "(tool_calls" not in lowered
    assert '"text"' not in text
    assert "'text'" not in text


async def _collect_turn(
    orch: Orchestrator,
    user_input: str,
    *,
    request_id: str = "r1",
    conversation_id: str = "c1",
) -> list[Any]:
    return [
        event
        async for event in orch.run_turn(
            user_input=user_input,
            conversation_id=conversation_id,
            request_id=request_id,
            model="m",
        )
    ]


def _capture_office(monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _fake(payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(dict(payload))
        return dict(reply)

    monkeypatch.setattr(registry_module, "_run_office_script", _fake)
    return calls


def _office_tool() -> Any:
    tool = build_default_registry().get("office_document")
    assert tool is not None
    return tool


# ── humanize primitives: date/time ────────────────────────────────────────


def test_spoken_datetime_is_human_readable_and_has_no_iso_syntax() -> None:
    speech = format_spoken_datetime(datetime(2026, 12, 17, 21, 34))  # noqa: DTZ001

    assert "Thursday" in speech
    assert "17" in speech
    assert "December" in speech
    assert "2026" in speech
    assert "9:34" in speech or "21:34" in speech
    assert not _ISO_DATETIME_RE.search(speech)
    assert "T21:" not in speech
    assert "+00:00" not in speech


@pytest.mark.parametrize(
    "value",
    [
        "2026-12-17T21:34:00",
        "2026-12-17T21:34:00+00:00",
        datetime(2026, 12, 17, 21, 34, tzinfo=UTC),
    ],
)
def test_spoken_datetime_never_leaks_iso_strings(value: Any) -> None:
    speech = format_spoken_datetime(value)

    assert speech
    assert not _ISO_DATETIME_RE.search(speech)
    assert "T21:34" not in speech
    assert "+00:00" not in speech
    assert "2026" in speech


def test_spoken_datetime_handles_none_and_unparseable_fallback() -> None:
    now_speech = format_spoken_datetime(None)
    assert now_speech
    assert not _ISO_DATETIME_RE.search(now_speech)
    assert not re.search(r"\d{4}-\d{2}-\d{2}T", now_speech)

    assert format_spoken_datetime("not a real timestamp") == "not a real timestamp"


def test_direct_datetime_intent_result_is_spoken_human_friendly() -> None:
    result = ToolResult(
        tool_id="get_current_datetime",
        ok=True,
        result={"local_iso": "2026-12-17T21:34:00"},
        verdict="done",
    )

    spoken = format_direct_result(DirectIntent("get_current_datetime"), result)

    assert "Thursday" in spoken
    assert "December" in spoken
    assert "2026" in spoken
    assert not _ISO_DATETIME_RE.search(spoken)
    assert "T21:34" not in spoken


class _FixedClockTool(Tool):
    def __init__(self) -> None:
        super().__init__(
            ToolDefinition(
                id="get_current_datetime",
                description="Return a fixed local clock reading.",
                input_schema={"type": "object", "properties": {}},
                result_schema={"type": "object"},
                risk_level=RiskLevel.LEVEL_1,
                permission_category="system:read",
                timeout_s=5.0,
            )
        )

    def execute(self, args: dict[str, Any]) -> ToolResult:
        del args
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"local_iso": "2026-12-17T21:34:00"},
            message="Current local time.",
            verdict="done",
        )


@pytest.mark.asyncio
async def test_datetime_turn_transcript_never_speaks_iso(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _offline(monkeypatch)
    registry = ToolRegistry()
    registry.register(_FixedClockTool())
    orch = Orchestrator(ollama=cast(Any, object()), registry=registry, policy=PolicyEngine())

    events = await _collect_turn(orch, "what is the current time", request_id="r-clock")

    spoken = " ".join(_assistant_texts(events))
    assert spoken
    assert "Thursday" in spoken
    assert "December" in spoken
    assert "2026" in spoken
    assert not _ISO_DATETIME_RE.search(spoken)
    assert "2026-12-17T" not in spoken
    assert "+00:00" not in spoken


# ── humanize primitives: artifact stripping ───────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('(tool_calls=[],"text":"Added the sheet to Budget.")', "Added the sheet to Budget."),
        ("{'tool_calls': [], 'text': 'Saved your file.'}", "Saved your file."),
        ('(tool_calls=[], "text": "Hello there.")', "Hello there."),
    ],
)
def test_strip_model_artifacts_extracts_inner_text(raw: str, expected: str) -> None:
    cleaned = strip_model_artifacts(raw)

    assert cleaned == expected
    _assert_no_raw_tool_wrapper(cleaned)


def test_strip_model_artifacts_removes_wrapper_without_text() -> None:
    for raw in ("(tool_calls=[])", "tool_calls=[]", '{"tool_calls": []}'):
        cleaned = strip_model_artifacts(raw)
        assert "tool_calls" not in cleaned.lower()
        assert not cleaned.strip()


def test_strip_model_artifacts_extracts_fenced_tool_json_but_preserves_code() -> None:
    fenced_tool = '```json\n{"tool_calls": [], "text": "Handled."}\n```'
    cleaned = strip_model_artifacts(fenced_tool)
    assert "Handled." in cleaned
    _assert_no_raw_tool_wrapper(cleaned)

    code = "Here is the helper:\n```python\ndef add(a, b):\n    return a + b\n```"
    preserved = strip_model_artifacts(code)
    assert "```python" in preserved
    assert "def add(a, b):" in preserved
    assert "return a + b" in preserved


def test_strip_model_artifacts_preserves_plain_prose() -> None:
    prose = "I have added the sheet and written the totals."
    assert strip_model_artifacts(prose) == prose


def test_humanize_reply_strips_artifacts_and_normalizes_whitespace() -> None:
    raw = '  (tool_calls=[],"text":"Added  the sheet to Budget.")  '
    cleaned = humanize_reply(raw)

    assert cleaned == "Added the sheet to Budget."
    _assert_no_raw_tool_wrapper(cleaned)


# ── humanize primitives: confirmation detection ───────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "yes",
        "Yeah",
        "go ahead",
        "Go ahead, do it",
        "do it",
        "correct",
        "Confirmed.",
        "please proceed",
        "proceed",
        "ok do it",
        "sure",
        "haan",
        "ji",
    ],
)
def test_confirmation_utterances_are_detected(text: str) -> None:
    assert is_confirmation_utterance(text) is True


@pytest.mark.parametrize(
    "text",
    ["no", "cancel", "what time is it", "open excel", "which sheet should I use?"],
)
def test_non_confirmation_utterances_are_not_mistaken(text: str) -> None:
    assert is_confirmation_utterance(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "Please confirm if this is correct.",
        "Would you like me to close the workbook?",
        "Shall I delete the extra rows?",
        "Do you want me to write that to Sheet1?",
    ],
)
def test_assistant_confirmation_questions_are_detected(text: str) -> None:
    assert is_confirmation_question(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "Done - added the sheet to Book1.",
        "Which workbook should I use?",
        "I have cleared the range.",
    ],
)
def test_normal_assistant_statements_are_not_confirmation_questions(text: str) -> None:
    assert is_confirmation_question(text) is False


# ── orchestrator: artifact hygiene + no raw JSON spoken ───────────────────


class _ChunkProvider:
    def __init__(self, *chunks: str) -> None:
        self._chunks = chunks

    async def chat_stream(self, **kwargs: Any) -> Any:
        del kwargs
        for chunk in self._chunks:
            yield chunk


@pytest.mark.asyncio
async def test_clean_spoken_text_extracts_inner_text_from_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _offline(monkeypatch)
    raw = '(tool_calls=[],"text":"Added the sheet to Budget.")'

    assert clean_spoken_text(raw) == "Added the sheet to Budget."


@pytest.mark.asyncio
async def test_run_turn_speaks_inner_text_not_tool_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _offline(monkeypatch)
    provider = _ChunkProvider('(tool_calls=[],"text":"Here is your answer.")')
    orch = Orchestrator(
        ollama=cast(Any, provider),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )

    events = await _collect_turn(orch, "hello", request_id="r-artifact")

    final_spoken = " ".join(_assistant_texts(events))
    streamed = _streamed_text(events)
    assert "Here is your answer." in final_spoken
    assert "Here is your answer." in streamed
    for text in (final_spoken, streamed):
        _assert_no_raw_tool_wrapper(text)


@pytest.mark.asyncio
async def test_run_turn_never_speaks_raw_tool_json_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _offline(monkeypatch)
    raw = (
        '```json\n{"tool_calls":[{"tool_id":"office_document",'
        '"arguments":{"app":"excel","action":"add_sheet"}}],"text":""}\n```'
    )
    provider = _ChunkProvider("Here is the answer. ", raw)
    orch = Orchestrator(
        ollama=cast(Any, provider),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )

    events = await _collect_turn(orch, "hello", request_id="r-raw-json")

    final_spoken = " ".join(_assistant_texts(events))
    streamed = _streamed_text(events)
    for text in (final_spoken, streamed):
        assert '"tool_calls"' not in text
        assert '"arguments"' not in text
        assert '"action"' not in text
        assert "office_document" not in text
        assert "```" not in text


def test_clean_spoken_text_suppresses_raw_tool_json() -> None:
    raw = '{"tool_calls":[{"tool_id":"browser_control","arguments":{"action":"scroll"}}]}'
    cleaned = clean_spoken_text(raw)
    assert "tool_calls" not in cleaned
    assert "browser_control" not in cleaned


# ── orchestrator: confirmation reply executes instead of looping ──────────


class _ConfirmationLLM:
    """Repeats the confirm question unless told the user already confirmed."""

    def __init__(self, tool_call: dict[str, Any] | None = None) -> None:
        self.messages: list[dict[str, Any]] = []
        self.structured_calls = 0
        self.tool_call = tool_call or {
            "tool_id": "office_document",
            "arguments": {
                "app": "excel",
                "action": "close_other_workbooks",
                "keep": "Budget.xlsx",
            },
        }

    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        self.structured_calls += 1
        self.messages = [dict(message) for message in kwargs.get("messages", [])]
        guidance = "\n".join(str(message.get("content", "")) for message in self.messages)
        if _CONFIRMATION_FOLLOWUP_RE.search(guidance):
            return {"tool_calls": [dict(self.tool_call)], "text": ""}
        return {"tool_calls": [], "text": _CONFIRMATION_QUESTION}

    async def chat_stream(self, **kwargs: Any) -> Any:
        self.messages = [dict(message) for message in kwargs.get("messages", [])]
        yield _CONFIRMATION_QUESTION


def _prior_confirmation_history() -> Any:
    return SimpleNamespace(
        id="c-confirm",
        title="Excel workbooks",
        updated_at="2026-12-17T21:34:00+00:00",
        messages=[
            SimpleNamespace(
                id="m1",
                role="user",
                text="close the other Excel workbooks except Budget.xlsx",
                timestamp="2026-12-17T21:33:00+00:00",
            ),
            SimpleNamespace(
                id="m2",
                role="assistant",
                text=_CONFIRMATION_QUESTION,
                timestamp="2026-12-17T21:33:01+00:00",
            ),
        ],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["yes", "go ahead", "correct"])
async def test_confirmation_reply_executes_tool_without_repeating_question(
    monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    _offline(monkeypatch, _prior_confirmation_history())
    calls = _capture_office(
        monkeypatch,
        {
            "ok": True,
            "detail": "closed other workbook(s)",
            "workbook": "Budget.xlsx",
            "sheet": "Sheet1",
        },
    )
    llm = _ConfirmationLLM()
    orch = Orchestrator(
        ollama=cast(Any, llm),
        registry=build_default_registry(),
        policy=PolicyEngine(),
    )

    events = await _collect_turn(orch, reply, request_id=f"r-{reply}", conversation_id="c-confirm")

    assert calls, "confirmation reply did not execute the Excel tool"
    assert calls[0]["app"] == "excel"
    assert calls[0]["action"] == "close_other_workbooks"
    assert calls[0]["keep"] == "Budget.xlsx"

    assert any(
        isinstance(event, ToolResultEvent) and event.tool_id == "office_document"
        for event in events
    )
    assert not [event for event in events if isinstance(event, AssistantErrorEvent)]
    spoken = " ".join(_assistant_texts(events))
    assert "confirm" not in spoken.lower()
    assert not is_confirmation_question(spoken)
    assert "please confirm" not in _streamed_text(events).lower()


@pytest.mark.asyncio
async def test_confirmation_prompt_includes_prior_assistant_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _offline(monkeypatch, _prior_confirmation_history())
    _capture_office(
        monkeypatch,
        {"ok": True, "detail": "closed other workbook(s)", "workbook": "Budget.xlsx"},
    )
    llm = _ConfirmationLLM()
    orch = Orchestrator(
        ollama=cast(Any, llm),
        registry=build_default_registry(),
        policy=PolicyEngine(),
    )

    events = await _collect_turn(orch, "yes", request_id="r-prompt", conversation_id="c-confirm")

    combined = "\n".join(str(message.get("content", "")) for message in llm.messages)
    assert "confirm" in combined.lower()
    assert any(
        message.get("role") == "assistant" and "confirm" in str(message.get("content", "")).lower()
        for message in llm.messages
    )
    assert not [event for event in events if isinstance(event, AssistantErrorEvent)]


# ── office_document schema + continuity routing ───────────────────────────


def test_office_document_schema_exposes_new_excel_actions_and_fields() -> None:
    tool = _office_tool()
    assert tool.definition.risk_level == RiskLevel.LEVEL_2
    assert tool.definition.permission_category == "document:write"

    schema = tool.definition.input_schema
    actions = set(schema["properties"]["action"]["enum"])
    assert _EXCEL_ACTIONS <= actions

    properties = schema["properties"]
    for key in (
        "values",
        "rows",
        "save",
        "keep",
        "bold",
        "number_format",
        "fill_color",
        "font_color",
        "row",
        "count",
    ):
        assert key in properties, f"office_document schema missing {key}"


def test_office_document_is_auto_allowed_level2() -> None:
    decision = PolicyEngine().evaluate(
        tool_id="office_document",
        args={"app": "excel", "action": "list_workbooks"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="document:write",
    )
    assert decision.decision == PolicyDecision.ALLOW


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"app": "excel", "action": "list_workbooks"}, {"action": "list_workbooks"}),
        (
            {"app": "excel", "action": "select_workbook", "name": "Budget.xlsx"},
            {"action": "select_workbook", "name": "Budget.xlsx"},
        ),
        ({"app": "excel", "action": "list_sheets"}, {"action": "list_sheets"}),
        (
            {"app": "excel", "action": "select_sheet", "sheet": "Summary"},
            {"action": "select_sheet", "sheet": "Summary"},
        ),
        (
            {"app": "excel", "action": "close_workbook", "name": "Book1", "save": True},
            {"action": "close_workbook", "name": "Book1", "save": True},
        ),
        (
            {"app": "excel", "action": "close_other_workbooks", "keep": "Budget.xlsx"},
            {"action": "close_other_workbooks", "keep": "Budget.xlsx"},
        ),
        (
            {"app": "excel", "action": "delete_sheet", "sheet": "Temp"},
            {"action": "delete_sheet", "sheet": "Temp"},
        ),
        (
            {
                "app": "excel",
                "action": "clear_range",
                "sheet": "Data",
                "range": "A1:D5",
            },
            {"action": "clear_range", "sheet": "Data", "range": "A1:D5"},
        ),
        (
            {
                "app": "excel",
                "action": "delete_rows",
                "sheet": "Data",
                "row": 3,
                "count": 2,
            },
            {"action": "delete_rows", "sheet": "Data", "row": 3, "count": 2},
        ),
        (
            {
                "app": "excel",
                "action": "format_range",
                "sheet": "Data",
                "range": "A1:D1",
                "bold": True,
                "number_format": "0.00",
                "fill_color": "FFFF00",
                "font_color": "000000",
            },
            {
                "action": "format_range",
                "sheet": "Data",
                "range": "A1:D1",
                "bold": True,
                "number_format": "0.00",
                "fill_color": "FFFF00",
                "font_color": "000000",
            },
        ),
        (
            {
                "app": "excel",
                "action": "write_cells",
                "values": [["Month", "Revenue"], ["Jan", 120000]],
            },
            {
                "action": "write_cells",
                "values": [["Month", "Revenue"], ["Jan", 120000]],
            },
        ),
        (
            {
                "app": "excel",
                "action": "write_cells",
                "cell": "A1",
                "rows": [["Month", "Revenue"], ["Jan", 120000]],
            },
            {
                "action": "write_cells",
                "cell": "A1",
                "rows": [["Month", "Revenue"], ["Jan", 120000]],
            },
        ),
        (
            {"app": "excel", "action": "add_sheet", "name": "Summary"},
            {"action": "add_sheet", "name": "Summary"},
        ),
        (
            {
                "app": "excel",
                "action": "add_chart",
                "range": "A1:B5",
                "chart_type": "column",
                "title": "Sales",
            },
            {
                "action": "add_chart",
                "range": "A1:B5",
                "chart_type": "column",
                "title": "Sales",
            },
        ),
    ],
)
def test_excel_actions_route_to_active_workbook_script(
    monkeypatch: pytest.MonkeyPatch,
    args: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    calls = _capture_office(
        monkeypatch,
        {
            "ok": True,
            "detail": "done",
            "workbook": "Budget.xlsx",
            "sheet": "Data",
        },
    )

    result = _office_tool().execute(args)

    assert result.ok is True
    assert result.verdict == "done"
    assert calls
    payload = calls[0]
    assert set(payload) <= _OFFICE_ALLOWED_KEYS
    assert payload["app"] == "excel"
    assert payload == {"app": "excel", **expected}
    assert result.result.get("workbook") == "Budget.xlsx"
    assert result.result.get("sheet") == "Data"


@pytest.mark.parametrize(
    "args",
    [
        {"app": "excel", "action": "select_workbook"},
        {"app": "excel", "action": "select_sheet"},
        {"app": "excel", "action": "delete_sheet"},
        {"app": "excel", "action": "clear_range"},
        {"app": "excel", "action": "delete_rows"},
        {"app": "excel", "action": "format_range"},
        {"app": "excel", "action": "write_cells"},
    ],
)
def test_new_excel_actions_validate_required_fields_without_running_script(
    monkeypatch: pytest.MonkeyPatch, args: dict[str, Any]
) -> None:
    calls = _capture_office(monkeypatch, {"ok": True, "detail": "should not run"})

    result = _office_tool().execute(args)

    assert result.ok is False
    assert result.verdict in {"ask", "failed"}
    assert calls == []


def test_excel_payload_drops_code_like_keys_and_passes_values_as_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _capture_office(
        monkeypatch,
        {"ok": True, "detail": "wrote 2 row(s)", "workbook": "Book1", "sheet": "Sheet1"},
    )

    result = _office_tool().execute(
        {
            "app": "excel",
            "action": "write_cells",
            "values": [["Month", "Revenue"], ["Jan", 120000]],
            "script": "Remove-Item C:\\ -Recurse",
            "command": "calc.exe",
        }
    )

    assert result.ok is True
    assert len(calls) == 1
    assert set(calls[0]) <= _OFFICE_ALLOWED_KEYS
    assert "script" not in calls[0]
    assert "command" not in calls[0]
    assert calls[0]["values"] == [["Month", "Revenue"], ["Jan", 120000]]
    assert result.result.get("workbook") == "Book1"
    assert result.result.get("sheet") == "Sheet1"


def test_excel_sheet_names_are_data_not_shell_code(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_office(
        monkeypatch,
        {"ok": True, "detail": "selected", "workbook": "Book1", "sheet": "Sheet1"},
    )
    hostile = "Sheet1'; Remove-Item C:\\ -Recurse; #"

    result = _office_tool().execute({"app": "excel", "action": "select_sheet", "sheet": hostile})

    assert calls
    assert calls[0]["sheet"] == hostile
    assert result.ok is True


@pytest.mark.parametrize(
    "args",
    [
        {"app": "excel", "action": "add_sheet", "name": "Summary"},
        {
            "app": "excel",
            "action": "write_cells",
            "values": [["Month", "Revenue"], ["Jan", 120000]],
        },
        {"app": "excel", "action": "format_range", "range": "A1:B2", "bold": True},
        {"app": "excel", "action": "clear_range", "range": "A1:B2"},
        {"app": "excel", "action": "delete_rows", "row": 1},
        {"app": "excel", "action": "delete_sheet", "sheet": "Temp"},
    ],
)
def test_excel_actions_never_create_a_new_workbook_implicitly(
    monkeypatch: pytest.MonkeyPatch, args: dict[str, Any]
) -> None:
    calls = _capture_office(
        monkeypatch,
        {"ok": False, "error": "no_workbook_open", "detail": "no_workbook_open"},
    )

    result = _office_tool().execute(args)

    assert calls
    assert calls[0]["action"] == args["action"]
    assert "new_workbook" not in str(calls[0])
    assert result.ok is False
    assert result.verdict == "failed"
    text = f"{result.error_code or ''} {result.message or ''}".lower()
    assert "no workbook" in text or "no_workbook_open" in text


def test_list_workbooks_does_not_create_a_workbook(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_office(
        monkeypatch,
        {
            "ok": True,
            "detail": "2 workbook(s) open",
            "workbooks": [
                {"name": "Budget.xlsx", "full_name": "C:\\Budget.xlsx", "sheets": ["Sheet1"]}
            ],
            "active_workbook": "Budget.xlsx",
        },
    )

    result = _office_tool().execute({"app": "excel", "action": "list_workbooks"})

    assert result.ok is True
    assert calls == [{"app": "excel", "action": "list_workbooks"}]


# ── browser_control registration/schema/policy/routing ────────────────────


def _browser_tool() -> Any:
    tool = build_default_registry().get("browser_control")
    assert tool is not None
    return tool


def test_browser_control_schema_matches_contract() -> None:
    tool = _browser_tool()
    definition = tool.definition

    assert definition.id == "browser_control"
    assert definition.risk_level == RiskLevel.LEVEL_2
    assert definition.permission_category == "input:control"
    assert definition.timeout_s == _BROWSER_TIMEOUT_S

    schema = definition.input_schema
    actions = set(schema["properties"]["action"]["enum"])
    assert _BROWSER_ACTIONS <= actions
    assert "action" in schema.get("required", [])
    for key in ("query", "text", "direction", "amount", "url"):
        assert key in schema["properties"]


def test_browser_control_registered_in_web_group_and_policy_allows() -> None:
    registry = build_default_registry()
    definitions = {definition.id: definition for definition in registry.list_tools()}
    assert "browser_control" in definitions
    assert definitions["browser_control"].group == "web"
    assert registry_module._TOOL_GROUPS.get("browser_control") == "web"  # noqa: SLF001

    decision = PolicyEngine().evaluate(
        tool_id="browser_control",
        args={"action": "new_tab"},
        risk_level=RiskLevel.LEVEL_2,
        permission_category="input:control",
    )
    assert decision.decision == PolicyDecision.ALLOW


def test_browser_control_register_helper_registers_tool() -> None:
    registry = ToolRegistry()
    browser_actions.register(registry)

    tool = registry.get("browser_control")
    assert tool is not None
    assert isinstance(tool, BrowserControl)
    assert tool.definition.id == "browser_control"


class _BrowserBridge:
    """In-memory stand-ins for every lazy browser/input/UIA helper."""

    def __init__(self) -> None:
        self.combos: list[str] = []
        self.texts: list[str] = []
        self.scrolls: list[tuple[int, int, int, int]] = []
        self.clicks: list[dict[str, Any]] = []
        self.reads: list[dict[str, Any]] = []
        self.browse_calls: list[dict[str, Any]] = []
        self.focus_result: dict[str, Any] = {
            "ok": True,
            "window": "Docs - Google Chrome",
            "browser": "chrome",
            "rect": {"x": 100, "y": 100, "width": 800, "height": 600},
        }

    def focus(self) -> dict[str, Any]:
        return dict(self.focus_result)

    def send_combo(self, combo: str, repeat: int = 1) -> dict[str, Any]:
        del repeat
        self.combos.append(combo)
        return {"ok": True}

    def send_text(self, text: str) -> dict[str, Any]:
        self.texts.append(text)
        return {"ok": True, "typed": len(text)}

    def send_scroll(self, x: int, y: int, dx: int, dy: int) -> dict[str, Any]:
        self.scrolls.append((x, y, dx, dy))
        return {"ok": True, "cursor_x": x, "cursor_y": y}

    def uia_click(
        self, name: str, *, role: str = "link", window: str = "", index: int = 1
    ) -> dict[str, Any]:
        self.clicks.append({"name": name, "role": role, "window": window, "index": index})
        return {
            "ok": True,
            "clicked": name,
            "role": role,
            "window": window or self.focus_result["window"],
            "how": "click",
            "count": 1,
        }

    def uia_read_page(self, *, window: str = "", limit: int = 4000) -> dict[str, Any]:
        self.reads.append({"window": window, "limit": limit})
        return {
            "ok": True,
            "window": self.focus_result["window"],
            "text": "Hello from the page.",
            "truncated": False,
        }

    def browse_to_window(
        self,
        url: str,
        title: str,
        host: str,
        *,
        timeout: float,
        new_tab: bool = False,
    ) -> dict[str, Any]:
        del title
        self.browse_calls.append({"url": url, "host": host, "timeout": timeout, "new_tab": new_tab})
        return {
            "ok": True,
            "before_title": "New Tab - Google Chrome",
            "after_title": "Example - Google Chrome",
            "browser": "chrome",
            "url": url,
        }

    def await_title(self, url: str, *, before_title: str = "") -> str | None:
        del url, before_title
        return "Example - Google Chrome"

    def normalize_url(self, raw: str) -> tuple[str, str]:
        text = raw.strip()
        if not text or " " in text:
            msg = "invalid url"
            raise ValueError(msg)
        if "://" not in text:
            text = f"https://{text}"
        if not text.startswith(("http://", "https://")):
            msg = "invalid scheme"
            raise ValueError(msg)
        host = text.split("://", 1)[1].split("/", 1)[0]
        return text, host

    def display_host(self, host: str) -> str:
        return host

    def launch_url(self, url: str, *, timeout: float) -> Any:
        del timeout
        return SimpleNamespace(returncode=0, stdout="", stderr="", url=url)


def _install_browser_bridge(
    monkeypatch: pytest.MonkeyPatch, bridge: _BrowserBridge | None = None
) -> _BrowserBridge:
    bridge = bridge or _BrowserBridge()
    monkeypatch.setattr(browser_actions, "_is_windows", lambda: True)
    monkeypatch.setattr(browser_actions, "_focus_browser_window", bridge.focus)
    monkeypatch.setattr(browser_actions, "_send_combo", bridge.send_combo)
    monkeypatch.setattr(browser_actions, "_send_text", bridge.send_text)
    monkeypatch.setattr(browser_actions, "_send_scroll", bridge.send_scroll)
    monkeypatch.setattr(browser_actions, "_uia_click", bridge.uia_click)
    monkeypatch.setattr(browser_actions, "_uia_read_page", bridge.uia_read_page)
    monkeypatch.setattr(browser_actions, "_browse_to_window", bridge.browse_to_window)
    monkeypatch.setattr(browser_actions, "_await_title", bridge.await_title)
    monkeypatch.setattr(browser_actions, "_normalize_url", bridge.normalize_url)
    monkeypatch.setattr(browser_actions, "_display_host", bridge.display_host)
    monkeypatch.setattr(browser_actions, "_launch_url", bridge.launch_url)
    return bridge


@pytest.mark.parametrize(
    ("action", "combo"),
    [
        ("new_tab", "Ctrl+T"),
        ("close_tab", "Ctrl+W"),
        ("next_tab", "Ctrl+Tab"),
        ("prev_tab", "Ctrl+Shift+Tab"),
        ("reopen_tab", "Ctrl+Shift+T"),
        ("back", "Alt+Left"),
        ("forward", "Alt+Right"),
        ("reload", "F5"),
    ],
)
def test_browser_key_actions_route_to_expected_shortcut(
    monkeypatch: pytest.MonkeyPatch, action: str, combo: str
) -> None:
    bridge = _install_browser_bridge(monkeypatch)

    result = BrowserControl().execute({"action": action})

    assert result.ok is True
    assert result.verdict == "done"
    assert result.result.get("action") == action
    assert bridge.combos == [combo]


def test_browser_scroll_routes_direction_and_amount(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = _install_browser_bridge(monkeypatch)
    amount = 2

    result = BrowserControl().execute({"action": "scroll", "direction": "up", "amount": amount})

    assert result.ok is True
    assert result.result.get("action") == "scroll"
    assert result.result.get("direction") == "up"
    assert result.result.get("amount") == amount
    assert bridge.scrolls == [(500, 400, 0, -amount)]


def test_browser_search_types_query_in_address_bar(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = _install_browser_bridge(monkeypatch)

    result = BrowserControl().execute({"action": "search", "query": "python tutorials"})

    assert result.ok is True
    assert result.result.get("action") == "search"
    assert result.result.get("query") == "python tutorials"
    assert bridge.combos == ["Ctrl+L", "Enter"]
    assert bridge.texts == ["python tutorials"]


@pytest.mark.parametrize(
    "args",
    [{"action": "click_link", "text": "Contact"}, {"action": "click_link", "query": "Contact"}],
)
def test_browser_click_link_routes_to_uia_link_click(
    monkeypatch: pytest.MonkeyPatch, args: dict[str, Any]
) -> None:
    bridge = _install_browser_bridge(monkeypatch)

    result = BrowserControl().execute(args)

    assert result.ok is True
    assert result.result.get("action") == "click_link"
    assert result.result.get("clicked") == "Contact"
    assert bridge.clicks
    assert bridge.clicks[0]["name"] == "Contact"
    assert bridge.clicks[0]["role"] == "link"


def test_browser_read_page_returns_visible_text(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = _install_browser_bridge(monkeypatch)

    result = BrowserControl().execute({"action": "read_page"})

    assert result.ok is True
    assert result.result.get("action") == "read_page"
    assert result.result.get("text") == "Hello from the page."
    assert bridge.reads and bridge.reads[0]["window"] == "Docs - Google Chrome"


def test_browser_select_tab_routes_number_and_title(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = _install_browser_bridge(monkeypatch)

    expected_tab = 2
    numbered = BrowserControl().execute({"action": "select_tab", "query": "2"})
    assert numbered.ok is True
    assert numbered.result.get("action") == "select_tab"
    assert numbered.result.get("tab") == expected_tab
    assert bridge.combos == ["Ctrl+2"]

    named = BrowserControl().execute({"action": "select_tab", "query": "Docs"})
    assert named.ok is True
    assert named.result.get("action") == "select_tab"
    assert bridge.clicks
    assert bridge.clicks[0]["name"] == "Docs"
    assert bridge.clicks[0]["role"] == "tab"


@pytest.mark.parametrize("query", ["0", "10"])
def test_browser_select_tab_rejects_out_of_range_numbers(
    monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    bridge = _install_browser_bridge(monkeypatch)

    result = BrowserControl().execute({"action": "select_tab", "query": query})

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code == "invalid_arguments"
    assert bridge.combos == []
    assert bridge.clicks == []


def test_browser_open_url_routes_to_navigation_and_verifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = _install_browser_bridge(monkeypatch)

    result = BrowserControl().execute({"action": "open_url", "url": "example.com"})

    assert result.ok is True
    assert result.result.get("action") == "open_url"
    assert result.result.get("url") == "https://example.com"
    assert result.result.get("verified") is True
    assert bridge.browse_calls
    assert bridge.browse_calls[0]["url"] == "https://example.com"
    assert bridge.browse_calls[0]["host"] == "example.com"


@pytest.mark.parametrize(
    "args",
    [
        {"action": "scroll", "direction": "sideways"},
        {"action": "scroll", "amount": 0},
        {"action": "click_link"},
        {"action": "search"},
        {"action": "select_tab"},
        {"action": "open_url", "url": "not a url"},
    ],
)
def test_browser_action_validation_fails_cleanly_before_bridge(
    monkeypatch: pytest.MonkeyPatch, args: dict[str, Any]
) -> None:
    bridge = _install_browser_bridge(monkeypatch)

    result = BrowserControl().execute(args)

    assert result.ok is False
    assert result.verdict == "ask"
    assert result.error_code in {"invalid_arguments", "invalid_url"}
    assert bridge.combos == []
    assert bridge.texts == []
    assert bridge.scrolls == []
    assert bridge.browse_calls == []


def _force_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    patched = False
    for module in (browser_actions, browser_mod):
        if hasattr(module, "_is_windows"):
            monkeypatch.setattr(module, "_is_windows", lambda: False)
            patched = True
        if hasattr(module, "_IS_WINDOWS"):
            monkeypatch.setattr(module, "_IS_WINDOWS", False)
            patched = True
    if not patched:
        pytest.fail("browser_actions has no platform guard to simulate non-Windows")


def test_browser_control_reports_unsupported_platform_off_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_off_windows(monkeypatch)

    result = _browser_tool().execute({"action": "new_tab"})

    assert result.ok is False
    assert result.verdict == "failed"
    assert result.error_code == "unsupported_platform"
    assert result.message


@pytest.mark.parametrize("action", ["do_everything", "", "launch_missiles"])
def test_browser_control_rejects_unknown_actions_cleanly(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    _force_off_windows(monkeypatch)

    result = _browser_tool().execute({"action": action})

    assert result.ok is False
    assert result.verdict in {"ask", "failed"}
    assert not isinstance(result, Exception)


def test_browser_control_is_advertised_for_browser_requests() -> None:
    registry = build_default_registry()
    ids = {
        tool.id
        for tool in _relevant_tools(
            registry.list_tools(), "open a new tab in the browser and scroll down"
        )
    }
    assert "browser_control" in ids
    assert "act" in ids


def test_office_document_is_advertised_for_excel_requests() -> None:
    registry = build_default_registry()
    ids = {tool.id for tool in _relevant_tools(registry.list_tools(), "add a sheet in Excel")}
    assert "office_document" in ids
    assert "act" in ids


class _BrowserLLM:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.messages: list[dict[str, Any]] = []

    async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
        self.messages = [dict(message) for message in kwargs.get("messages", [])]
        return dict(self.payload)

    async def chat_stream(self, **kwargs: Any) -> Any:
        del kwargs
        yield ""


@pytest.mark.asyncio
async def test_browser_action_is_routed_through_registry_and_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(orchestrator_module, "append_turn", lambda record: None)
    monkeypatch.setattr(orchestrator_module, "get_conversation", lambda conversation_id: None)
    received: list[dict[str, Any]] = []

    def _fake_execute(self: Any, args: dict[str, Any]) -> ToolResult:
        received.append(dict(args))
        return ToolResult(
            tool_id=self.definition.id,
            ok=True,
            result={"action": str(args.get("action") or "")},
            message="Scrolled down in the browser.",
            verdict="done",
        )

    monkeypatch.setattr(BrowserControl, "execute", _fake_execute)
    llm = _BrowserLLM(
        {
            "tool_calls": [
                {
                    "tool_id": "browser_control",
                    "arguments": {"action": "scroll", "direction": "down", "amount": 3},
                }
            ],
            "text": "",
        }
    )
    orch = Orchestrator(
        ollama=cast(Any, llm),
        registry=build_default_registry(),
        policy=PolicyEngine(),
    )
    turn = TurnRecord(
        request_id="r-browser",
        conversation_id="c-browser",
        user_input="scroll down in the browser",
        category=CATEGORY_LOCAL_ACTION,
    )

    events = [
        event
        async for event in orch._run_loop(  # noqa: SLF001
            user_input="scroll down in the browser",
            category=CATEGORY_LOCAL_ACTION,
            context={},
            request_id="r-browser",
            conversation_id="c-browser",
            turn=turn,
            model="m",
        )
    ]

    assert received == [{"action": "scroll", "direction": "down", "amount": 3}]
    catalog = "\n".join(
        str(message.get("content", ""))
        for message in llm.messages
        if message.get("role") == "system"
    )
    assert "- browser_control:" in catalog

    tool_events = [event for event in events if isinstance(event, ToolResultEvent)]
    assert len(tool_events) == 1
    assert tool_events[0].tool_id == "browser_control"
    assert tool_events[0].success is True
    spoken = " ".join(_assistant_texts(events))
    assert "Scrolled down" in spoken
    _assert_no_raw_tool_wrapper(spoken)
