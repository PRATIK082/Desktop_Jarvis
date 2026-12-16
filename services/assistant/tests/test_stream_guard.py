"""The reply guard may trim scratchpad, never swallow a real answer.

Live report: asking "Are you able to listen to my voice?" produced the canned
apology "Sorry, I could not answer that. Please rephrase." because the
leak-guard held the opening, found nothing clean, and substituted its own text.
"""

from __future__ import annotations

from typing import Any, cast

import pytest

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
