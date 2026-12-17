"""OpenAI-compatible cloud LLM adapter.

Credentials are injected by the trusted application boundary; this module
never reads environment variables, persists secrets, or logs request headers.
The adapter is intentionally not wired into routing until the secure native
credential handoff and per-request consent flow are complete.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import time
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from jarvis.providers.safety import LLMProviderError
from jarvis.providers.structured_parse import extract_json_object
from jarvis.telemetry.logger import log_event

DEFAULT_TIMEOUT_S = 45.0
MAX_RETRIES = 2
MAX_ERROR_BODY_CHARS = 512
MAX_API_KEY_CHARS = 8192
MAX_TIMEOUT_S = 600
MAX_RETRIES_LIMIT = 3
MAX_MODEL_ID_CHARS = 256
MIN_TEMPERATURE = -2.0
MAX_TEMPERATURE = 2.0
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVER_ERROR = 500
# Bounded connect/pool/write phases; read timeout stays user-configured so
# long cloud generations still work while an unreachable host fails fast.
CONNECT_TIMEOUT_S = 5.0
POOL_TIMEOUT_S = 5.0
WRITE_TIMEOUT_S = 10.0
DISCOVERY_TIMEOUT_S = 10.0
RETRY_BACKOFF_BASE_S = 0.25


def _http_timeout(read_s: float) -> httpx.Timeout:
    read = max(0.001, float(read_s))
    return httpx.Timeout(
        connect=min(CONNECT_TIMEOUT_S, read),
        read=read,
        write=min(WRITE_TIMEOUT_S, read),
        pool=min(POOL_TIMEOUT_S, read),
    )


class OpenAICompatibleError(LLMProviderError):
    """Provider-neutral error with stable, sanitized messages."""

    _MESSAGES = {
        "provider_auth_error": "cloud provider rejected authentication",
        "provider_rate_limited": "cloud provider rate limit reached",
        "provider_server_error": "cloud provider is temporarily unavailable",
        "provider_http_error": "cloud provider returned an HTTP error",
        "provider_connection_error": "cloud provider connection failed",
        "provider_malformed_response": "cloud provider returned a malformed response",
        "provider_timeout": "cloud response timed out",
    }

    def __init__(self, error_code: str, status_code: int | None = None) -> None:
        message = self._MESSAGES.get(error_code, "cloud provider request failed")
        if error_code == "provider_http_error" and status_code is not None:
            message = f"cloud provider returned HTTP {status_code}"
        super().__init__(message, error_code)


class InvalidProviderConfig(ValueError):
    """Safe input validation errors for provider configuration."""

    _MESSAGES = {
        "invalid_base_url": "base_url must be an absolute HTTPS URL without embedded credentials",
        "insecure_base_url": (
            "cloud provider URLs must use HTTPS; HTTP is allowed only for loopback"
        ),
        "invalid_api_key": "a valid API key is required",
        "invalid_timeout": "timeout_s must be greater than 0 and at most 600",
        "invalid_retry_count": "max_retries must be between 0 and 3",
        "invalid_model": "model must be a non-empty identifier",
        "missing_chat_model": "model is required for cloud chat",
        "invalid_temperature": "temperature must be between -2 and 2",
        "missing_embedding_model": "embedding model is required",
    }

    def __init__(self, error_code: str) -> None:
        super().__init__(self._MESSAGES.get(error_code, "invalid provider configuration"))


def _provider_error(error_code: str, status_code: int | None = None) -> OpenAICompatibleError:
    return OpenAICompatibleError(error_code, status_code)


def _value_error(error_code: str) -> InvalidProviderConfig:
    return InvalidProviderConfig(error_code)


def _stream_delta(event: object) -> str | None:
    """Extract the text delta from one decoded stream event, if present."""
    if not isinstance(event, dict):
        return None
    choices = event.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    choice = choices[0]
    if not isinstance(choice, dict):
        return None
    delta = choice.get("delta")
    if not isinstance(delta, dict):
        return None
    content = delta.get("content")
    if isinstance(content, str) and content:
        return content
    return None


async def _sse_deltas(response: httpx.Response) -> AsyncIterator[str]:
    """Yield text deltas from a Server-Sent Events response line by line."""
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        if data == "[DONE]":
            return
        try:
            event = json.loads(data)
        except json.JSONDecodeError as exc:
            raise _provider_error("provider_malformed_response") from exc
        content = _stream_delta(event)
        if content is not None:
            yield content


def _validate_base_url(base_url: str) -> str:
    """Require HTTPS, except for explicitly local development endpoints."""
    parsed = urlsplit(base_url)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise _value_error("invalid_base_url")

    is_loopback = parsed.hostname.lower() == "localhost"
    try:
        is_loopback = is_loopback or ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        pass
    if parsed.scheme != "https" and not is_loopback:
        raise _value_error("insecure_base_url")
    return base_url.rstrip("/")


def _error_for_status(status_code: int) -> OpenAICompatibleError:
    if status_code in {HTTP_UNAUTHORIZED, HTTP_FORBIDDEN}:
        return _provider_error("provider_auth_error")
    if status_code == HTTP_TOO_MANY_REQUESTS:
        return _provider_error("provider_rate_limited")
    if status_code >= HTTP_SERVER_ERROR:
        return _provider_error("provider_server_error")
    return _provider_error("provider_http_error", status_code)


class OpenAICompatibleProvider:
    """Async chat-completions adapter for OpenAI-compatible HTTPS APIs.

    The API key is held only in this instance's memory. Call close() when the
    provider is retired. Pass an injected httpx client only for tests.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_retries: int = MAX_RETRIES,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not api_key or not api_key.strip() or len(api_key) > MAX_API_KEY_CHARS:
            raise _value_error("invalid_api_key")
        if timeout_s <= 0 or timeout_s > MAX_TIMEOUT_S:
            raise _value_error("invalid_timeout")
        if max_retries < 0 or max_retries > MAX_RETRIES_LIMIT:
            raise _value_error("invalid_retry_count")

        self._api_key = api_key
        self.base_url = _validate_base_url(base_url)
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=_http_timeout(timeout_s),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            follow_redirects=False,
            limits=httpx.Limits(
                max_connections=16,
                max_keepalive_connections=16,
                keepalive_expiry=60.0,
            ),
        )
        self._active_stream_task: asyncio.Task[object] | None = None

    def _request_timeout(self, timeout_s: float | None = None) -> httpx.Timeout:
        read_s = self.timeout_s if timeout_s is None else min(self.timeout_s, timeout_s)
        return _http_timeout(read_s)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        timeout_s: float | None = None,
        retries: int | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Retry only connection establishment; never retry timeouts or HTTP errors.

        A read/write timeout means the request already reached the provider and
        may still be generating; retrying it would multiply the wait.
        """
        max_retries = (
            self.max_retries if retries is None else max(0, min(retries, self.max_retries))
        )
        timeout = self._request_timeout(timeout_s)
        for attempt in range(max_retries + 1):
            try:
                response = await self._client.request(
                    method,
                    path,
                    timeout=timeout,
                    **kwargs,
                )
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                if attempt >= max_retries:
                    code = (
                        "provider_timeout"
                        if isinstance(exc, httpx.TimeoutException)
                        else "provider_connection_error"
                    )
                    raise _provider_error(code) from exc
                delay = RETRY_BACKOFF_BASE_S * (2**attempt)
                log_event(
                    "jarvis.providers.openai_compatible",
                    "cloud_request_retry",
                    level="warning",
                    details={
                        "attempt": attempt + 1,
                        "delay_s": delay,
                        "error": type(exc).__name__,
                    },
                )
                await asyncio.sleep(delay)
            except httpx.TimeoutException as exc:
                raise _provider_error("provider_timeout") from exc
            except httpx.RequestError as exc:
                raise _provider_error("provider_connection_error") from exc
            else:
                if response.status_code >= HTTP_BAD_REQUEST:
                    raise _error_for_status(response.status_code)
                return response
        raise _provider_error("provider_connection_error")

    @staticmethod
    def _json_object(response: httpx.Response) -> dict[str, object]:
        try:
            value = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise _provider_error("provider_malformed_response") from exc
        if not isinstance(value, dict):
            raise _provider_error("provider_malformed_response")
        return value

    async def health_check(self) -> bool:
        try:
            await self._request(
                "GET",
                "/models",
                timeout_s=DISCOVERY_TIMEOUT_S,
                retries=0,
            )
        except (OpenAICompatibleError, httpx.HTTPError):
            return False
        else:
            return True

    async def list_models(self) -> list[str]:
        response = await self._request("GET", "/models")
        payload = self._json_object(response)
        data = payload.get("data")
        if not isinstance(data, list):
            raise _provider_error("provider_malformed_response")
        return [
            item["id"]
            for item in data
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        ]

    async def show_model(self, model: str) -> dict[str, object]:
        if not model or len(model) > MAX_MODEL_ID_CHARS:
            raise _value_error("invalid_model")
        response = await self._request("GET", f"/models/{quote(model, safe='')}")
        return self._json_object(response)

    async def chat_stream(
        self,
        messages: list[dict[str, object]],
        model: str | None = None,
        temperature: float = 0.2,
    ) -> AsyncIterator[str]:
        """Yield text deltas from a Server-Sent Events chat completion."""
        if not model:
            raise _value_error("missing_chat_model")
        if not MIN_TEMPERATURE <= temperature <= MAX_TEMPERATURE:
            raise _value_error("invalid_temperature")

        payload: dict[str, object] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }
        task = asyncio.current_task()
        self._active_stream_task = task
        started = time.monotonic()
        first_chunk_ms: float | None = None
        try:
            async with self._client.stream(
                "POST",
                "/chat/completions",
                json=payload,
                timeout=self._request_timeout(),
            ) as response:
                if response.status_code >= HTTP_BAD_REQUEST:
                    raise _error_for_status(response.status_code)
                async for content in _sse_deltas(response):
                    if first_chunk_ms is None:
                        first_chunk_ms = round((time.monotonic() - started) * 1000.0, 1)
                    yield content
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException as exc:
            raise _provider_error("provider_timeout") from exc
        except httpx.RequestError as exc:
            raise _provider_error("provider_connection_error") from exc
        finally:
            if self._active_stream_task is task:
                self._active_stream_task = None
            log_event(
                "jarvis.providers.openai_compatible",
                "cloud_chat_stream_complete",
                duration_ms=round((time.monotonic() - started) * 1000.0, 1),
                details={"model": model, "first_token_ms": first_chunk_ms},
            )

    async def chat_structured(
        self,
        messages: list[dict[str, object]],
        schema: dict[str, object],
        model: str | None = None,
        temperature: float = 0.1,
    ) -> dict[str, object]:
        """Request JSON-object output and parse it without executing model data."""
        if not model:
            raise _value_error("missing_chat_model")
        if not MIN_TEMPERATURE <= temperature <= MAX_TEMPERATURE:
            raise _value_error("invalid_temperature")
        structured_messages = [
            *messages,
            {
                "role": "system",
                "content": (
                    "Return only a JSON object matching this JSON schema. "
                    + json.dumps(schema, separators=(",", ":"))
                ),
            },
        ]
        started = time.monotonic()
        try:
            response = await self._request(
                "POST",
                "/chat/completions",
                json={
                    "model": model,
                    "messages": structured_messages,
                    "temperature": temperature,
                    "stream": False,
                    "response_format": {"type": "json_object"},
                },
            )
            result = self._structured_object(response)
        except Exception as exc:  # noqa: BLE001 — re-raised after timing log
            log_event(
                "jarvis.providers.openai_compatible",
                "cloud_chat_structured_failed",
                level="warning",
                duration_ms=round((time.monotonic() - started) * 1000.0, 1),
                details={"model": model, "error": type(exc).__name__},
            )
            raise
        log_event(
            "jarvis.providers.openai_compatible",
            "cloud_chat_structured_complete",
            duration_ms=round((time.monotonic() - started) * 1000.0, 1),
            details={"model": model},
        )
        return result

    def _structured_object(self, response: httpx.Response) -> dict[str, object]:
        payload = self._json_object(response)
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise _provider_error("provider_malformed_response")
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise _provider_error("provider_malformed_response")
        result = extract_json_object(content)
        if result is None:
            raise _provider_error("provider_malformed_response")
        return result

    async def embed(self, text: str, model: str | None = None) -> list[float]:
        if not model:
            raise _value_error("missing_embedding_model")
        response = await self._request(
            "POST",
            "/embeddings",
            json={"model": model, "input": text},
        )
        payload = self._json_object(response)
        data = payload.get("data")
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            raise _provider_error("provider_malformed_response")
        embedding = data[0].get("embedding")
        if not isinstance(embedding, list) or not all(
            isinstance(value, (int, float)) and not isinstance(value, bool) for value in embedding
        ):
            raise _provider_error("provider_malformed_response")
        return [float(value) for value in embedding]

    async def cancel_generation(self) -> None:
        task = self._active_stream_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def get_runtime_metrics(self) -> dict[str, object]:
        return {
            "provider": "openai_compatible",
            "base_url": self.base_url,
            "timeout_s": self.timeout_s,
            "stream_active": self._active_stream_task is not None,
        }

    async def close(self) -> None:
        """Close the HTTP client and clear retained credential material."""
        await self.cancel_generation()
        self._client.headers.pop("Authorization", None)
        if self._owns_client:
            await self._client.aclose()
        self._api_key = ""
