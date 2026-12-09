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
        "what is my network status",
        "connect to Airtel_chetak",
        "disconnect the wifi",
        "list wifi networks",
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
