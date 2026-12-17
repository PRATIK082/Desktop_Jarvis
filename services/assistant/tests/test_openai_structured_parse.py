"""Hermetic tests for tolerant JSON parsing in chat_structured."""

from __future__ import annotations

import json

import httpx
import pytest

from jarvis.providers.openai_compatible import (
    OpenAICompatibleError,
    OpenAICompatibleProvider,
)


def _provider(handler: httpx.MockTransport) -> tuple[OpenAICompatibleProvider, httpx.AsyncClient]:
    client = httpx.AsyncClient(
        transport=handler,
        base_url="https://provider.example/v1",
        headers={"Authorization": "Bearer test-secret"},
    )
    return OpenAICompatibleProvider("test-secret", client=client), client


def _content_provider(content: object) -> tuple[OpenAICompatibleProvider, httpx.AsyncClient]:
    return _provider(
        httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={"choices": [{"message": {"content": content}}]},
            )
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('{"answer":"ok"}', {"answer": "ok"}),
        ('```json\n{"answer":"ok"}\n```', {"answer": "ok"}),
        ('```\n{"answer":"ok"}\n```', {"answer": "ok"}),
        ('Here is the result:\n{"answer":"ok"}\nThanks', {"answer": "ok"}),
        (
            'prefix {"answer":"a } b { c", "nested": {"x": [1, 2]}} suffix',
            {"answer": "a } b { c", "nested": {"x": [1, 2]}},
        ),
    ],
)
async def test_structured_parse_accepts_raw_fenced_and_embedded_json(
    content: str,
    expected: dict[str, object],
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}}]},
        )

    provider, client = _provider(httpx.MockTransport(handler))
    try:
        result = await provider.chat_structured(
            [{"role": "user", "content": "respond"}],
            {"type": "object"},
            model="model-a",
        )
    finally:
        await client.aclose()

    assert result == expected
    assert len(requests) == 1
    sent = json.loads(requests[0].content)
    assert sent["stream"] is False
    assert sent["response_format"] == {"type": "json_object"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json at all",
        "plain prose without any braces",
        "[1, 2, 3]",
        '{"broken": ',
    ],
)
async def test_structured_parse_preserves_malformed_error_for_non_json(
    content: str,
) -> None:
    provider, client = _content_provider(content)
    try:
        with pytest.raises(OpenAICompatibleError) as exc_info:
            await provider.chat_structured(
                [{"role": "user", "content": "respond"}],
                {"type": "object"},
                model="model-a",
            )
    finally:
        await client.aclose()

    assert exc_info.value.error_code == "provider_malformed_response"
    assert str(exc_info.value) == "cloud provider returned a malformed response"


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, 42, ["not", "a", "string"]])
async def test_structured_parse_preserves_malformed_error_for_non_string_content(
    content: object,
) -> None:
    provider, client = _content_provider(content)
    try:
        with pytest.raises(OpenAICompatibleError) as exc_info:
            await provider.chat_structured(
                [{"role": "user", "content": "respond"}],
                {"type": "object"},
                model="model-a",
            )
    finally:
        await client.aclose()

    assert exc_info.value.error_code == "provider_malformed_response"


@pytest.mark.asyncio
async def test_structured_parse_preserves_http_error_codes() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(429, text="slow down"))
    provider, client = _provider(transport)
    try:
        with pytest.raises(OpenAICompatibleError) as exc_info:
            await provider.chat_structured(
                [{"role": "user", "content": "respond"}],
                {"type": "object"},
                model="model-a",
            )
    finally:
        await client.aclose()

    assert exc_info.value.error_code == "provider_rate_limited"
