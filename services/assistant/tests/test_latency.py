"""Regression tests for voice-turn latency (keep-alive, classification, metrics).

Hermetic: Ollama HTTP traffic is captured through httpx.MockTransport, and the
orchestrator uses the in-memory mock provider. No live model or UI is needed.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast

import httpx
import pytest

import jarvis.orchestration.orchestrator as orchestrator_module
from jarvis.api.ollama import OllamaClient
from jarvis.orchestration.events import LatencyMetricEvent
from jarvis.orchestration.orchestrator import (
    CATEGORY_CONVERSATION,
    CATEGORY_DOCUMENT,
    CATEGORY_LOCAL_ACTION,
    CATEGORY_MEMORY,
    CATEGORY_SCHEDULED,
    Orchestrator,
    clean_spoken_text,
    honest_tool_reply,
)
from jarvis.policy.engine import PolicyEngine
from jarvis.providers.base import MockOllamaProvider
from jarvis.tools.registry import ToolRegistry

_STREAM_BODY = (
    '{"message":{"content":"ok"},"done":false}\n'
    '{"message":{"content":""},"done":true}\n'
)
_STRUCTURED_BODY = json.dumps({"tool_calls": [], "text": "ok"})
_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "tool_calls": {"type": "array"},
        "text": {"type": "string"},
    },
    "required": ["tool_calls", "text"],
}


@pytest.fixture
def captured_payloads(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Capture every /api/chat JSON payload sent by OllamaClient."""
    payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload: dict[str, object] = json.loads(request.content)
        payloads.append(payload)
        if payload.get("stream") is True:
            return httpx.Response(200, text=_STREAM_BODY)
        return httpx.Response(200, json={"message": {"content": _STRUCTURED_BODY}})

    real_client = httpx.AsyncClient

    def client_factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    # Patch the httpx module itself (same object ollama.py imported).
    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    return payloads


@pytest.mark.asyncio
async def test_chat_stream_keeps_model_warm(
    captured_payloads: list[dict[str, object]],
) -> None:
    client = OllamaClient("http://127.0.0.1:11434")
    try:
        chunks = [
            chunk
            async for chunk in client.chat_stream(
                [{"role": "user", "content": "hello"}], model="qwen3:14b"
            )
        ]
    finally:
        await client.close()
    assert "".join(chunks) == "ok"
    assert len(captured_payloads) == 1
    assert captured_payloads[0]["keep_alive"] == "30m"


@pytest.mark.asyncio
async def test_chat_structured_keeps_model_warm(
    captured_payloads: list[dict[str, object]],
) -> None:
    client = OllamaClient("http://127.0.0.1:11434")
    try:
        result = await client.chat_structured(
            [{"role": "user", "content": "hello"}], _SCHEMA, model="qwen3:14b"
        )
    finally:
        await client.close()
    assert result["text"] == "ok"
    assert len(captured_payloads) == 1
    assert captured_payloads[0]["keep_alive"] == "30m"


def _orchestrator() -> Orchestrator:
    return Orchestrator(
        ollama=MockOllamaProvider(),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )


@pytest.mark.parametrize(
    "utterance",
    [
        "what time is it",
        "what's the time",
        "current time",
        "tell me the time",
        "what date is it",
        "today's date",
        "what's today's date",
        "open notepad",
        "can you open excel",
        "please open the browser",
        "close notepad",
        "focus notepad",
        "type hello",
        "search the web for python",
        "now open Excel",
        "first close notepad",
        "just open the browser",
        "then focus notepad",
        "give me the top news",
        "show me top technology news",
        "share market top 10 news of today",
        "Tell me top 10 news of India today",
        "tell me the share market news today",
        "try with Indian news",
        "what is my network status",
        "connect to Airtel_chetak",
        "disconnect the wifi",
        "list wifi networks",
        # Day-to-day desktop control: these must reach the tool catalog so
        # windows_agent/open_application are even offered to the model.
        "can you take control of my pc",
        "take control of my computer",
        "control my desktop",
        "use my computer to do this",
        "click the ok button",
        "press enter",
        "scroll down",
        "maximize the window",
        "type in the search box",
    ],
)
def test_genuine_requests_classify_as_local_action(utterance: str) -> None:
    assert _orchestrator()._classify(utterance) == CATEGORY_LOCAL_ACTION


@pytest.mark.parametrize(
    "utterance",
    [
        "I'll see you next time",
        "thank you very much. done",
        "the weather is nice today",
        "this file is interesting",
        "tell me about open source",
        "hello there",
        "write a poem about the sea",
        "create a short story",
        "copy this idea down",
        "update me on the plan",
        # Must not become desktop actions: no imperative, no computer object.
        "I want to take control of my life",
        "how do I control my weight",
        "my computer is slow",
        "clicking sounds are annoying",
    ],
)
def test_chatter_does_not_enter_the_tool_loop(utterance: str) -> None:
    assert _orchestrator()._classify(utterance) == CATEGORY_CONVERSATION


def test_other_categories_still_classify() -> None:
    orch = _orchestrator()
    assert orch._classify("remember that I like tea") == CATEGORY_MEMORY
    assert orch._classify("schedule a reminder to call mom") == CATEGORY_SCHEDULED
    assert orch._classify("search my documents for invoices") == CATEGORY_DOCUMENT


@pytest.mark.asyncio
async def test_total_turn_metric_is_measured() -> None:
    events = [
        event
        async for event in _orchestrator().run_turn(
            user_input="hello",
            conversation_id="latency-test-conv",
            request_id="latency-test-req",
        )
    ]
    metrics = [e for e in events if isinstance(e, LatencyMetricEvent) and e.name == "total_turn"]
    assert len(metrics) == 1
    assert metrics[0].duration_ms > 0.0


@pytest.mark.asyncio
async def test_proposal_timeout_cancels_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out proposal must cancel GPU work instead of leaving it queued."""

    class _StallingLLM:
        def __init__(self) -> None:
            self.cancelled = 0

        async def chat_structured(self, **kwargs: Any) -> dict[str, Any]:
            await asyncio.sleep(0.5)
            return {"tool_calls": [], "text": ""}

        async def cancel_generation(self) -> None:
            self.cancelled += 1

    monkeypatch.setattr(orchestrator_module, "TOOL_PROPOSAL_TIMEOUT_S", 0.01)
    llm = _StallingLLM()
    orch = Orchestrator(
        ollama=cast(Any, llm), registry=ToolRegistry(), policy=PolicyEngine()
    )
    proposal = await orch._request_tool_proposal([], "r1")  # noqa: SLF001
    assert proposal == {"tool_calls": [], "text": ""}
    assert llm.cancelled == 1, "GPU generation was left running after timeout"


@pytest.mark.asyncio
async def test_warm_up_sends_keep_alive(
    captured_payloads: list[dict[str, object]],
) -> None:
    """Startup warm-up must also pin the model with keep_alive."""
    client = OllamaClient("http://127.0.0.1:11434")
    try:
        assert await client.warm_up(model="lfm3-audio:latest") is True
    finally:
        await client.close()
    assert len(captured_payloads) == 1
    assert captured_payloads[0]["keep_alive"] == "30m"
    assert captured_payloads[0]["stream"] is False


@pytest.mark.asyncio
async def test_first_token_timeout_cancels_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model that never starts streaming is cancelled with a clear error."""

    class _StallingStream:
        def __init__(self) -> None:
            self.cancelled = 0

        async def chat_stream(self, **kwargs: Any) -> Any:
            await asyncio.sleep(0.5)
            yield "too late"

        async def cancel_generation(self) -> None:
            self.cancelled += 1

    monkeypatch.setattr(orchestrator_module, "FIRST_TOKEN_TIMEOUT_S", 0.01)
    llm = _StallingStream()
    orch = Orchestrator(
        ollama=cast(Any, llm), registry=ToolRegistry(), policy=PolicyEngine()
    )
    events = [
        event
        async for event in orch._stream_conversational(  # noqa: SLF001
            [{"role": "user", "content": "hi"}], "r1", model="m"
        )
    ]
    errors = [e for e in events if e.type == "assistant_error"]
    assert len(errors) == 1
    assert errors[0].code == "first_token_timeout"
    assert llm.cancelled == 1
    assert not [e for e in events if e.type == "stream_chunk"]


@pytest.mark.asyncio
async def test_first_token_guard_only_applies_to_first_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gap between later tokens uses TOKEN_TIMEOUT_S, not the first-token bound."""

    class _SlowAfterFirst:
        async def chat_stream(self, **kwargs: Any) -> Any:
            yield "a"
            await asyncio.sleep(0.05)
            yield "b"

        async def cancel_generation(self) -> None:
            return None

    monkeypatch.setattr(orchestrator_module, "FIRST_TOKEN_TIMEOUT_S", 0.01)
    monkeypatch.setattr(orchestrator_module, "TOKEN_TIMEOUT_S", 5.0)
    orch = Orchestrator(
        ollama=cast(Any, _SlowAfterFirst()),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )
    events = [
        event
        async for event in orch._stream_conversational(  # noqa: SLF001
            [{"role": "user", "content": "hi"}], "r1", model="m"
        )
    ]
    assert "".join(e.delta for e in events if e.type == "stream_chunk") == "ab"
    assert not [e for e in events if e.type == "assistant_error"]


@pytest.mark.asyncio
async def test_first_token_metric_logs_warm_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """warm=True is logged when the provider can cheaply report residency."""

    class _RecordingLogger:
        def __init__(self) -> None:
            self.records: list[tuple[str, dict[str, object] | None]] = []

        def info(self, event: str, extra: dict[str, object] | None = None) -> None:
            self.records.append((event, extra))

        def warning(self, event: str, extra: dict[str, object] | None = None) -> None:
            self.records.append((event, extra))

    class _WarmLLM:
        async def is_model_loaded(self, model: str | None) -> bool:
            return True

        async def chat_stream(self, **kwargs: Any) -> Any:
            yield "hello"

    rec_logger = _RecordingLogger()
    monkeypatch.setattr(orchestrator_module, "logger", rec_logger)
    orch = Orchestrator(
        ollama=cast(Any, _WarmLLM()), registry=ToolRegistry(), policy=PolicyEngine()
    )
    events = [
        event
        async for event in orch._stream_conversational(  # noqa: SLF001
            [{"role": "user", "content": "hi"}], "r1", model="m"
        )
    ]
    assert "".join(e.delta for e in events if e.type == "stream_chunk") == "hello"
    first = [extra for event, extra in rec_logger.records if event == "first_token_latency_ms"]
    assert first
    assert first[0] is not None
    assert first[0]["warm"] is True


@pytest.mark.asyncio
async def test_first_stream_chunk_emitted_before_reply_completes() -> None:
    """Tokens are yielded as they arrive, not buffered until the reply ends."""

    class _SlowProvider:
        def __init__(self) -> None:
            self.stream_finished = False

        async def chat_stream(self, **kwargs: Any) -> Any:
            yield "Hello"
            await asyncio.sleep(0.05)
            yield " world"
            await asyncio.sleep(0.05)
            self.stream_finished = True
            yield "!"

    provider = _SlowProvider()
    orch = Orchestrator(
        ollama=cast(Any, provider),
        registry=ToolRegistry(),
        policy=PolicyEngine(),
    )
    deltas: list[str] = []
    first_chunk_before_completion = False
    async for event in orch.run_turn(
        user_input="hello",
        conversation_id="stream-conv",
        request_id="stream-req",
        model="m",
    ):
        if event.type == "stream_chunk":
            deltas.append(event.delta)
            if len(deltas) == 1:
                first_chunk_before_completion = not provider.stream_finished
    assert first_chunk_before_completion, "first chunk was buffered until completion"
    assert deltas == ["Hello", " world", "!"]


# ── Leaked model planning must never reach the user -------------------------

@pytest.mark.parametrize(
    "leaked",
    [
        "No tool call is needed. The user's request is to \"try with Indian news,\" "
        "which is a general instruction without requiring any specific tool execution.",
        "unverified",
        "done",
        "asks for clarification about the issue to check. No tool call is needed",
        "I will inform them that I cannot proceed with this request.",
        "Let me check the current status of your computer.",
    ],
)
def test_leaked_planning_is_stripped_from_spoken_text(leaked: str) -> None:
    """These exact strings appeared as assistant bubbles in the user's UI."""
    assert clean_spoken_text(leaked) == ""


def test_repeated_sentences_are_not_spoken_three_times() -> None:
    once = "Therefore, no tool call is needed. The user's request is to try Indian news."
    assert clean_spoken_text(f"{once} {once} {once}") == ""


def test_clean_spoken_text_keeps_a_real_answer() -> None:
    answer = "Notepad is open and focused. Your note is saved."
    assert clean_spoken_text(answer) == answer


def test_honest_reply_never_returns_a_bare_verdict() -> None:
    reply = honest_tool_reply("get_top_news", "unverified", "the feed timed out")
    assert "unverified" not in reply.lower()
    assert "could not confirm" in reply.lower()
    assert "the feed timed out" in reply


def test_honest_reply_drops_traceback_noise() -> None:
    reply = honest_tool_reply(
        "get_top_news",
        "failed",
        "News is offline - the RSS feed could not be reached: "
        "<urlopen error [Errno 11001] getaddrinfo failed>",
    )
    assert "Errno" not in reply
    assert "urlopen" not in reply
    assert reply.lower().startswith("that did not work")
