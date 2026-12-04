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
from collections.abc import AsyncIterator
from urllib.parse import quote, urlsplit

import httpx

from jarvis.providers.safety import LLMProviderError

DEFAULT_TIMEOUT_S = 45.0
MAX_RETRIES = 2
MAX_ERROR_BODY_CHARS = 512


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
    if status_code in {401, 403}:
        return _provider_error("provider_auth_error")
    if status_code == 429:
        return _provider_error("provider_rate_limited")
    if status_code >= 500:
        return _provider_error("provider_server_error")
    return _provider_error(
        f"cloud provider returned HTTP {status_code}",
        "provider_http_error",
    )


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
        if not api_key or not api_key.strip() or len(api_key) > 8192:
            raise _value_error("invalid_api_key")
        if timeout_s <= 0 or timeout_s > 600:
            raise _value_error("invalid_timeout")
        if max_retries < 0 or max_retries > 3:
            raise _value_error("invalid_retry_count")

        self._api_key = api_key
        self.base_url = _validate_base_url(base_url)
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout_s),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            follow_redirects=False,
        )
        self._active_stream_task: asyncio.Task[object] | None = None

    async def _request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        """Retry only connection/timeouts; never retry provider HTTP errors."""
        for attempt in range(self.max_retries + 1):
            try:
                response = await self._client.request(
                    method,
                    path,
                    timeout=self.timeout_s,
                    **kwargs,
                )
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout) as exc:
                if attempt >= self.max_retries:
                    raise _provider_error(
                        "cloud provider connection timed out or failed",
                        "provider_connection_error",
                    ) from exc
                await asyncio.sleep(0.25 * (2**attempt))
            except httpx.RequestError as exc:
                raise _provider_error(
                    "cloud provider request failed",
                    "provider_connection_error",
                ) from exc
            else:
                if response.status_code >= 400:
                    raise _error_for_status(response.status_code)
                return response
        raise _provider_error("provider_connection_error")

    @staticmethod
    def _json_object(response: httpx.Response) -> dict[str, object]:
        try:
            value = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise _provider_error(
                "cloud provider returned malformed JSON",
                "provider_malformed_response",
            ) from exc
        if not isinstance(value, dict):
            raise _provider_error(
                "cloud provider returned an unexpected response",
                "provider_malformed_response",
            )
        return value

    async def health_check(self) -> bool:
        try:
            await self._request("GET", "/models")
        except (OpenAICompatibleError, httpx.HTTPError):
            return False
        else:
            return True

    async def list_models(self) -> list[str]:
        response = await self._request("GET", "/models")
        payload = self._json_object(response)
        data = payload.get("data")
        if not isinstance(data, list):
            raise _provider_error(
                "cloud provider model list has an unexpected shape",
                "provider_malformed_response",
            )
        return [
            item["id"]
            for item in data
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        ]

    async def show_model(self, model: str) -> dict[str, object]:
        if not model or len(model) > 256:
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
        if not -2.0 <= temperature <= 2.0:
            raise _value_error("invalid_temperature")

        payload: dict[str, object] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }
        task = asyncio.current_task()
        self._active_stream_task = task
        try:
            async with self._client.stream(
                "POST",
                "/chat/completions",
                json=payload,
                timeout=httpx.Timeout(self.timeout_s),
            ) as response:
                if response.status_code >= 400:
                    raise _error_for_status(response.status_code)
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
                        raise _provider_error(
                            "cloud provider sent a malformed stream event",
                            "provider_malformed_response",
                        ) from exc
                    if not isinstance(event, dict):
                        continue
                    choices = event.get("choices")
                    if not isinstance(choices, list) or not choices:
                        continue
                    choice = choices[0]
                    if not isinstance(choice, dict):
                        continue
                    delta = choice.get("delta")
                    if isinstance(delta, dict):
                        content = delta.get("content")
                        if isinstance(content, str) and content:
                            yield content
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException as exc:
            raise _provider_error("provider_timeout") from exc
        except httpx.RequestError as exc:
            raise _provider_error(
                "cloud streaming request failed",
                "provider_connection_error",
            ) from exc
        finally:
            if self._active_stream_task is task:
                self._active_stream_task = None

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
        if not -2.0 <= temperature <= 2.0:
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
        payload = self._json_object(response)
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise _provider_error(
                "cloud provider returned no structured completion",
                "provider_malformed_response",
            )
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise _provider_error(
                "cloud provider returned no structured content",
                "provider_malformed_response",
            )
        try:
            result = json.loads(content)
        except json.JSONDecodeError as exc:
            raise _provider_error(
                "cloud provider returned invalid structured JSON",
                "provider_malformed_response",
            ) from exc
        if not isinstance(result, dict):
            raise _provider_error(
                "structured completion must be a JSON object",
                "provider_malformed_response",
            )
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
            raise _provider_error(
                "cloud provider returned no embedding",
                "provider_malformed_response",
            )
        embedding = data[0].get("embedding")
        if not isinstance(embedding, list) or not all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in embedding
        ):
            raise _provider_error(
                "cloud provider returned an invalid embedding",
                "provider_malformed_response",
            )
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
