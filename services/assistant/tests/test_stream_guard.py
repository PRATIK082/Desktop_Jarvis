"""The reply guard may trim scratchpad, never swallow a real answer.

Live report: asking "Are you able to listen to my voice?" produced the canned
apology "Sorry, I could not answer that. Please rephrase." because the
leak-guard held the opening, found nothing clean, and substituted its own text.
"""

from __future__ import annotations

from typing import Any, cast

import pytest

import jarvis.orchestration.orchestrator as orchestrator_module
from jarvis.orchestration.events import StreamChunkEvent, TranscriptEvent
from jarvis.orchestration.orchestrator import Orchestrator
from jarvis.policy.engine import PolicyEngine
from jarvis.tools.registry import ToolRegistry


class _Provider:
    def __init__(self, *chunks: str) -> None:
        self._chunks = chunks

    async def chat_stream(self, **kwargs: Any) -> Any:
        for chunk in self._chunks:
            yield chunk


async def _spoken(provider: _Provider) -> str:
    orch = Orchestrator(
        ollama=cast(Any, provider),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )
    parts: list[str] = []
    async for event in orch._stream_conversational(
        [{"role": "user", "content": "hello"}], "req-guard"
    ):
        delta = getattr(event, "delta", None)
        if isinstance(delta, str):
            parts.append(delta)
    return "".join(parts)


@pytest.mark.asyncio
async def test_a_normal_answer_is_never_replaced_by_the_apology() -> None:
    spoken = await _spoken(_Provider("Yes, I can hear you clearly.", " Go ahead."))
    assert spoken == "Yes, I can hear you clearly. Go ahead."
    assert "Please rephrase" not in spoken


@pytest.mark.asyncio
async def test_a_short_answer_without_punctuation_still_reaches_the_user() -> None:
    spoken = await _spoken(_Provider("Hello there"))
    assert spoken == "Hello there"


@pytest.mark.asyncio
async def test_leading_scratchpad_is_dropped_but_the_answer_is_kept() -> None:
    spoken = await _spoken(
        _Provider("I will check the news for you.", " Here are the headlines.")
    )
    assert spoken == "Here are the headlines."


@pytest.mark.asyncio
async def test_apology_only_when_the_model_emitted_no_text() -> None:
    spoken = await _spoken(_Provider("", ""))
    # Plain language, not the old technical "language model" wording.
    assert "say it again" in spoken
    assert "language model" not in spoken


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("opening", "closing"),
    [("```json\n", "```"), ("~~~json\n", "~~~")],
)
async def test_prose_then_fenced_tool_json_is_suppressed_after_release(
    opening: str, closing: str
) -> None:
    provider = _Provider(
        "Here is the answer. ",
        opening,
        '{"action": "get_top_news", "args": {"query": "India", "limit": 10}}\n',
        closing,
    )
    orch = Orchestrator(
        ollama=cast(Any, provider),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )
    events = [
        event
        async for event in orch._stream_conversational(  # noqa: SLF001
            [{"role": "user", "content": "hello"}], "req-late-fence"
        )
    ]
    spoken = "".join(
        event.delta for event in events if isinstance(event, StreamChunkEvent)
    )
    assert "Here is the answer." in spoken
    assert "```" not in spoken
    assert "~~~" not in spoken
    assert '"action"' not in spoken
    assert "get_top_news" not in spoken


@pytest.mark.asyncio
async def test_prose_then_split_raw_tool_json_is_suppressed_after_release() -> None:
    orch = Orchestrator(
        ollama=cast(
            Any,
            _Provider(
                "Here is the answer. ",
                '{"action": "get_top_news", ',
                '"args": {"query": "India"}}',
            ),
        ),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )
    events = [
        event
        async for event in orch._stream_conversational(  # noqa: SLF001
            [{"role": "user", "content": "hello"}], "req-late-json"
        )
    ]
    spoken = "".join(
        event.delta for event in events if isinstance(event, StreamChunkEvent)
    )
    assert "Here is the answer." in spoken
    assert "{" not in spoken
    assert '"action"' not in spoken
    assert "get_top_news" not in spoken


@pytest.mark.asyncio
async def test_run_turn_prose_then_fenced_tool_json_has_clean_final_transcript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(orchestrator_module, "append_turn", lambda record: None)
    provider = _Provider(
        "Here is the answer. ",
        "```json\n",
        '{"action": "get_top_news", "args": {"query": "India", "limit": 10}}\n',
        "```",
    )
    orch = Orchestrator(
        ollama=cast(Any, provider),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )
    events = [
        event
        async for event in orch.run_turn(
            user_input="hello",
            conversation_id="c-late-fence",
            request_id="req-late-fence-final",
            model="m",
        )
    ]
    streamed = "".join(
        event.delta for event in events if isinstance(event, StreamChunkEvent)
    )
    finals = [
        event.text
        for event in events
        if isinstance(event, TranscriptEvent)
        and event.role == "assistant"
        and event.is_final
    ]
    assert finals
    assert "Here is the answer." in streamed
    for text in (streamed, *finals):
        assert "```" not in text
        assert '"action"' not in text
        assert "get_top_news" not in text


@pytest.mark.asyncio
async def test_ordinary_code_fence_answer_is_preserved_and_not_apologised() -> None:
    provider = _Provider(
        "Here is the helper:\n```python\n",
        "def add(a, b):\n    return a + b\n",
        "```",
    )
    spoken = await _spoken(provider)
    assert "```python" in spoken
    assert "def add(a, b):" in spoken
    assert "return a + b" in spoken
    assert "say it again" not in spoken.lower()


@pytest.mark.asyncio
async def test_run_turn_preserves_ordinary_code_fence_final_transcript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(orchestrator_module, "append_turn", lambda record: None)
    answer = "Here is the helper:\n```python\ndef add(a, b):\n    return a + b\n```"
    provider = _Provider(answer)
    orch = Orchestrator(
        ollama=cast(Any, provider),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )
    events = [
        event
        async for event in orch.run_turn(
            user_input="hello",
            conversation_id="c-code",
            request_id="req-code-final",
            model="m",
        )
    ]
    streamed = "".join(
        event.delta for event in events if isinstance(event, StreamChunkEvent)
    )
    finals = [
        event.text
        for event in events
        if isinstance(event, TranscriptEvent)
        and event.role == "assistant"
        and event.is_final
    ]
    assert finals
    assert "```python" in streamed
    assert "def add(a, b):" in streamed
    assert "```python" in finals[-1]
    assert "say it again" not in finals[-1].lower()
