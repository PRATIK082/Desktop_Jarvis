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

import jarvis.api.ollama as ollama_module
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

_STREAM_BODY = '{"message":{"content":"ok"},"done":false}\n{"message":{"content":""},"done":true}\n'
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
    orch = Orchestrator(ollama=cast(Any, llm), registry=ToolRegistry(), policy=PolicyEngine())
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


def _replace_transport(client: OllamaClient, handler: Any) -> httpx.AsyncClient:
    """Swap the client transport for a hermetic MockTransport."""
    return httpx.AsyncClient(
        base_url=client.base_url,
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.asyncio
async def test_is_model_loaded_uses_residency_hints_to_skip_extra_ps_call() -> None:
    """The warm/cold metric hint must not add an ``/api/ps`` call every turn."""
    ps_calls = 0
    chat_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ps_calls, chat_calls
        if request.url.path == "/api/ps":
            ps_calls += 1
            return httpx.Response(200, json={"models": []})
        if request.url.path == "/api/chat":
            chat_calls += 1
            payload = json.loads(request.content)
            if payload.get("stream") is True:
                return httpx.Response(200, text=_STREAM_BODY)
            return httpx.Response(200, json={"message": {"content": "hi"}})
        return httpx.Response(404)

    client = OllamaClient("http://127.0.0.1:11434")
    old_client = client._client  # noqa: SLF001
    await old_client.aclose()
    client._client = _replace_transport(client, handler)  # noqa: SLF001
    try:
        assert await client.is_model_loaded("qwen3:14b") is False
        assert ps_calls == 1
        # Cold hint is cached briefly: no immediate second /api/ps request.
        assert await client.is_model_loaded("qwen3:14b") is False
        assert ps_calls == 1
        chunks = [
            chunk
            async for chunk in client.chat_stream(
                [{"role": "user", "content": "hello"}], model="qwen3:14b"
            )
        ]
        assert "".join(chunks) == "ok"
        assert chat_calls == 1
        # A successful chat marks the model warm (keep_alive keeps it loaded).
        assert await client.is_model_loaded("qwen3:14b") is True
        assert await client.is_model_loaded("qwen3") is True
        assert ps_calls == 1
        assert await client.warm_up(model="qwen3:14b") is True
        assert chat_calls == 2  # noqa: PLR2004 — stream + warm-up requests
        assert await client.is_model_loaded("qwen3:14b") is True
        assert ps_calls == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_chat_structured_does_not_retry_read_timeout() -> None:
    """Read timeouts already waited; retrying would multiply latency."""
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        msg = "slow model"
        raise httpx.ReadTimeout(msg, request=request)

    client = OllamaClient("http://127.0.0.1:11434")
    old_client = client._client  # noqa: SLF001
    await old_client.aclose()
    client._client = _replace_transport(client, handler)  # noqa: SLF001
    try:
        with pytest.raises(httpx.ReadTimeout):
            await client.chat_structured(
                [{"role": "user", "content": "respond"}],
                _SCHEMA,
                model="qwen3:14b",
            )
        assert attempts == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_chat_structured_retries_connection_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connection failures are still retried with bounded attempts."""
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        msg = "refused"
        raise httpx.ConnectError(msg, request=request)

    monkeypatch.setattr(ollama_module, "BACKOFF_BASE_S", 0.0)
    client = OllamaClient("http://127.0.0.1:11434")
    old_client = client._client  # noqa: SLF001
    await old_client.aclose()
    client._client = _replace_transport(client, handler)  # noqa: SLF001
    try:
        with pytest.raises(httpx.ConnectError):
            await client.chat_structured(
                [{"role": "user", "content": "respond"}],
                _SCHEMA,
                model="qwen3:14b",
            )
        assert attempts == ollama_module.MAX_RETRY_ATTEMPTS
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_ollama_timeouts_are_bounded_per_phase() -> None:
    client = OllamaClient("http://127.0.0.1:11434", timeout_s=120.0)
    try:
        chat = client._timeout(client.timeout_s)  # noqa: SLF001
        assert chat.connect == ollama_module.CONNECT_TIMEOUT_S
        assert chat.read == 120.0  # noqa: PLR2004 — configured timeout preserved
        assert chat.write == ollama_module.WRITE_TIMEOUT_S
        assert chat.pool == ollama_module.POOL_TIMEOUT_S
        short = client._timeout(3.0)  # noqa: SLF001
        assert short.read == 3.0  # noqa: PLR2004
        assert short.connect <= 3.0  # noqa: PLR2004
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_cancel_generation_cancels_active_stream_task() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    client = OllamaClient("http://127.0.0.1:11434")
    old_client = client._client  # noqa: SLF001
    await old_client.aclose()
    client._client = _replace_transport(client, handler)  # noqa: SLF001
    task = asyncio.create_task(asyncio.sleep(10))
    client._active_stream_task = task  # noqa: SLF001
    try:
        await client.cancel_generation()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert "/api/generate/cancel" in paths
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_chat_structured_logs_timing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, object]]] = []

    def record_log(component: str, event: str, **kwargs: object) -> None:
        del component
        events.append((event, kwargs))

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json={"message": {"content": _STRUCTURED_BODY}})

    monkeypatch.setattr(ollama_module, "log_event", record_log)
    client = OllamaClient("http://127.0.0.1:11434")
    old_client = client._client  # noqa: SLF001
    await old_client.aclose()
    client._client = _replace_transport(client, handler)  # noqa: SLF001
    try:
        result = await client.chat_structured(
            [{"role": "user", "content": "respond"}],
            _SCHEMA,
            model="qwen3:14b",
        )
    finally:
        await client.close()
    assert result["text"] == "ok"
    assert any(event == "chat_structured_complete" for event, _ in events)
    details = next(kwargs for event, kwargs in events if event == "chat_structured_complete")
    assert isinstance(details.get("duration_ms"), float)
    assert details["duration_ms"] >= 0.0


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
    orch = Orchestrator(ollama=cast(Any, llm), registry=ToolRegistry(), policy=PolicyEngine())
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
    # Silence was the worst outcome: a stalled model used to produce no audio
    # at all, so the user heard nothing and asked "are you there?".
    spoken = "".join(e.delta for e in events if e.type == "stream_chunk")
    assert spoken.strip()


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

    calls: list[dict[str, object]] = []

    def _record_log(component: str, event: str, **kwargs: object) -> None:
        if event == "first_token_latency":
            calls.append(kwargs)

    class _WarmLLM:
        async def is_model_loaded(self, model: str | None) -> bool:
            return True

        async def chat_stream(self, **kwargs: Any) -> Any:
            yield "hello"

    monkeypatch.setattr(orchestrator_module, "log_event", _record_log)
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
    assert calls
    details = calls[0]["details"]
    assert isinstance(details, dict)
    assert details["warm"] is True
    assert details["model"] == "m"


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
        'No tool call is needed. The user\'s request is to "try with Indian news," '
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
