"""Offline contract and security tests for the OpenAI-compatible adapter."""

from __future__ import annotations

import json

import httpx
import pytest

import jarvis.providers.openai_compatible as openai_module
from jarvis.providers.base import LLMProvider
from jarvis.providers.openai_compatible import (
    OpenAICompatibleError,
    OpenAICompatibleProvider,
)


def _client(handler: httpx.MockTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=handler,
        base_url="https://provider.example/v1",
        headers={"Authorization": "Bearer test-secret"},
    )


def test_adapter_implements_provider_neutral_contract() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200))
    provider = OpenAICompatibleProvider("test-secret", client=_client(transport))
    assert isinstance(provider, LLMProvider)


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.com/v1",
        "https://user:password@api.example.com/v1",
        "https://api.example.com/v1?token=secret",
        "file:///tmp/provider",
    ],
)
def test_rejects_insecure_or_credential_bearing_urls(url: str) -> None:
    with pytest.raises(ValueError):
        OpenAICompatibleProvider("test-secret", base_url=url)


def test_allows_loopback_http_for_local_compatible_servers() -> None:
    provider = OpenAICompatibleProvider("test-secret", base_url="http://127.0.0.1:9000/v1")
    assert provider.base_url == "http://127.0.0.1:9000/v1"


@pytest.mark.asyncio
async def test_discovers_models_without_exposing_auth_header() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models"
        assert request.headers["authorization"] == "Bearer test-secret"
        return httpx.Response(200, json={"data": [{"id": "model-a"}, {"id": "model-b"}]})

    client = _client(httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider("test-secret", client=client)
    assert await provider.list_models() == ["model-a", "model-b"]
    assert await provider.health_check() is True
    await client.aclose()


@pytest.mark.asyncio
async def test_streams_sse_content_and_ignores_non_content_events() -> None:
    body = (
        'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":" JARVIS"}}]}\n\n'
        "data: [DONE]\n\n"
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        payload = json.loads(request.content)
        assert payload["stream"] is True
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    client = _client(httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider("test-secret", client=client)
    chunks = [
        chunk
        async for chunk in provider.chat_stream(
            [{"role": "user", "content": "hello"}],
            model="model-a",
        )
    ]
    assert "".join(chunks) == "Hello JARVIS"
    await client.aclose()


@pytest.mark.asyncio
async def test_structured_response_and_embedding() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"answer":"ok"}'}}]},
            )
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]})
        return httpx.Response(404)

    client = _client(httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider("test-secret", client=client)
    result = await provider.chat_structured(
        [{"role": "user", "content": "respond"}],
        {"type": "object"},
        model="model-a",
    )
    assert result == {"answer": "ok"}
    assert await provider.embed("hello", model="embed-a") == [0.1, 0.2]
    await client.aclose()


@pytest.mark.asyncio
async def test_provider_errors_do_not_include_response_body_or_secret() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="invalid key test-secret")

    client = _client(httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider("test-secret", client=client)
    with pytest.raises(OpenAICompatibleError) as error:
        await provider.list_models()
    assert "test-secret" not in str(error.value)
    assert "invalid key" not in str(error.value)
    assert error.value.error_code == "provider_auth_error"
    await client.aclose()


@pytest.mark.asyncio
async def test_rejects_non_object_structured_output() -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '["not", "an", "object"]'}}]},
        )

    client = _client(httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider("test-secret", client=client)
    with pytest.raises(OpenAICompatibleError):
        await provider.chat_structured(
            [{"role": "user", "content": "respond"}],
            {"type": "object"},
            model="model-a",
        )
    await client.aclose()


@pytest.mark.asyncio
async def test_read_timeout_is_not_retried_and_maps_to_provider_timeout() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        msg = "slow cloud"
        raise httpx.ReadTimeout(msg, request=request)

    client = _client(httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider("test-secret", client=client, max_retries=2)
    try:
        with pytest.raises(OpenAICompatibleError) as error:
            await provider.list_models()
        assert error.value.error_code == "provider_timeout"
        assert attempts == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_connection_errors_retry_within_configured_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        msg = "refused"
        raise httpx.ConnectError(msg, request=request)

    monkeypatch.setattr(openai_module, "RETRY_BACKOFF_BASE_S", 0.0)
    client = _client(httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider("test-secret", client=client, max_retries=2)
    try:
        with pytest.raises(OpenAICompatibleError) as error:
            await provider.list_models()
        assert error.value.error_code == "provider_connection_error"
        assert attempts == 3  # noqa: PLR2004 — 1 initial + 2 configured retries
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_health_check_fails_fast_without_retrying_connection_error() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        msg = "refused"
        raise httpx.ConnectError(msg, request=request)

    client = _client(httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider("test-secret", client=client, max_retries=2)
    try:
        assert await provider.health_check() is False
        assert attempts == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_http_timeouts_bound_connect_and_preserve_read_timeout() -> None:
    provider = OpenAICompatibleProvider("test-secret", timeout_s=45.0)
    try:
        timeout = provider._request_timeout()  # noqa: SLF001
        assert timeout.connect == openai_module.CONNECT_TIMEOUT_S
        assert timeout.read == 45.0  # noqa: PLR2004 — configured timeout preserved
        assert timeout.write == openai_module.WRITE_TIMEOUT_S
        assert timeout.pool == openai_module.POOL_TIMEOUT_S
        short = provider._request_timeout(3.0)  # noqa: SLF001
        assert short.read == 3.0  # noqa: PLR2004
        assert short.connect <= 3.0  # noqa: PLR2004
    finally:
        await provider.close()
