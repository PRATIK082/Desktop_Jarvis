"""Ollama local LLM client (Agent.md §8).

- Binds to local Ollama base URL (configurable, default 127.0.0.1:11434)
- health_check, list_models, show_model, chat_stream, chat_structured, embed,
  cancel_generation, get_runtime_metrics, close
- Timeouts, exponential backoff with limit for safe transient failures
- Structured error categories; never downloads a model without explicit approval
- Strict JSON schema validation for structured tool-plan responses
- Sanitizes tool outputs before returning them to the model
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, cast

import httpx

from jarvis.config import settings
from jarvis.providers.safety import LLMProviderError, sanitize_untrusted_output
from jarvis.providers.structured_parse import extract_json_object
from jarvis.telemetry.logger import log_event

HTTP_OK = 200
HTTP_NOT_FOUND = 404
HTTP_BAD_REQUEST = 400

# Retry only failures that happen while establishing a connection. Max attempts
# includes the original attempt, so max_attempts=3 => 1 initial + 2 retries.
MAX_RETRY_ATTEMPTS = 3
BACKOFF_BASE_S = 0.25
# Keep models resident between voice turns; a cold reload stalls the first
# token for tens of seconds.
DEFAULT_KEEP_ALIVE = "30m"
# Bounded per-phase timeouts for local HTTP calls. Connect/pool/write failures
# must fail fast; the read timeout still allows long local generations.
CONNECT_TIMEOUT_S = 5.0
POOL_TIMEOUT_S = 5.0
WRITE_TIMEOUT_S = 10.0
DISCOVERY_TIMEOUT_S = 10.0
EMBED_TIMEOUT_S = 30.0
WARM_UP_TIMEOUT_S = 60.0
CANCEL_TIMEOUT_S = 2.0
# Cheap residency hint used by the orchestrator's first-token metric. A model
# that just answered a chat/warm-up request stays resident thanks to
# keep_alive, so skip the extra /api/ps round-trip for a short window.
MODEL_RESIDENT_HINT_TTL_S = 60.0
MODEL_COLD_HINT_TTL_S = 2.0
CHAT_NUM_PREDICT = 512


def _bounded_timeout(read_s: float) -> httpx.Timeout:
    """Build a timeout with fast connect/pool/write phases and a bounded read."""
    read = max(0.001, float(read_s))
    return httpx.Timeout(
        connect=min(CONNECT_TIMEOUT_S, read),
        read=read,
        write=min(WRITE_TIMEOUT_S, read),
        pool=min(POOL_TIMEOUT_S, read),
    )


def _partial_tag_suffix(text: str, tag: str) -> int:
    """Length of the longest suffix of ``text`` that is a prefix of ``tag``."""
    max_len = min(len(text), len(tag) - 1)
    for i in range(max_len, 0, -1):
        if text.endswith(tag[:i]):
            return i
    return 0


def _entry_matches_model(entry: object, name: str) -> bool:
    """True when an ``/api/ps`` entry refers to ``name`` (tags optional)."""
    if not isinstance(entry, dict):
        return False
    loaded = str(entry.get("name") or entry.get("model") or "")
    if not loaded:
        return False
    base = name.split(":", maxsplit=1)[0]
    return loaded == name or loaded.split(":", maxsplit=1)[0] == base


class OllamaError(LLMProviderError):
    """Ollama-specific error retaining the shared provider error contract."""

    def __init__(self, message: str, error_code: str = "ollama_error") -> None:
        super().__init__(message, error_code)


class OllamaConnectionError(OllamaError):
    def __init__(self, message: str) -> None:
        super().__init__(message, "ollama_connection_error")


class OllamaTimeoutError(OllamaError):
    def __init__(self, message: str) -> None:
        super().__init__(message, "ollama_timeout")


class OllamaModelNotInstalledError(OllamaError):
    def __init__(self, model: str) -> None:
        message = f"model not installed: {model}"
        super().__init__(message, "ollama_model_not_installed")
        self.model = model


class OllamaContextLengthError(OllamaError):
    def __init__(self, message: str) -> None:
        super().__init__(message, "ollama_context_length")


class OllamaMalformedOutputError(OllamaError):
    def __init__(self, message: str) -> None:
        super().__init__(message, "ollama_malformed_output")


class OllamaInternalError(OllamaError):
    def __init__(self, message: str) -> None:
        super().__init__(message, "ollama_internal_error")


def _is_retriable(exc: Exception) -> bool:
    """Only connection-establishment failures are safe and cheap to retry.

    Read/write timeouts are not retried: the request already reached Ollama,
    generation may still be running, and waiting again multiplies latency.
    """
    retriable = (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.PoolTimeout,
    )
    return isinstance(exc, retriable)


async def _retry(fn: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
    """Run `fn` with exponential backoff, retrying only safe transient failures."""
    last_exc: Exception | None = None
    for attempt in range(MAX_RETRY_ATTEMPTS):
        try:
            return await fn(*args, **kwargs)
        except OllamaError:
            # Structured Ollama errors are not retried (model-not-installed,
            # context-length, malformed-output are permanent).
            raise
        except Exception as exc:  # noqa: BLE001 — classify below
            last_exc = exc
            if not _is_retriable(exc) or attempt == MAX_RETRY_ATTEMPTS - 1:
                break
            delay = BACKOFF_BASE_S * (2**attempt)
            log_event(
                "jarvis.api.ollama",
                "request_retry",
                level="warning",
                details={
                    "attempt": attempt + 1,
                    "delay_s": delay,
                    "error": type(exc).__name__,
                },
            )
            await asyncio.sleep(delay)
    if last_exc is not None:
        raise last_exc  # unreachable in practice; satisfies type checker
    _retry_exhausted = "unexpected retry exhaustion"
    raise OllamaError(_retry_exhausted, "ollama_internal_error")


def _sanitize_tool_output(output: Any) -> str:
    """Backward-compatible alias for the shared provider output sanitizer."""
    return sanitize_untrusted_output(output)


class OllamaClient:
    """Client for the local Ollama HTTP API."""

    def __init__(self, base_url: str, timeout_s: float = 120.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=_bounded_timeout(timeout_s),
            limits=httpx.Limits(
                max_connections=16,
                max_keepalive_connections=16,
                keepalive_expiry=60.0,
            ),
        )
        self._active_stream_task: asyncio.Task[object] | None = None
        self._model_warm_until: dict[str, float] = {}
        self._model_cold_until: dict[str, float] = {}

    # ── timeout / residency helpers --------------------------------------

    def _timeout(self, read_s: float) -> httpx.Timeout:
        return _bounded_timeout(min(self.timeout_s, read_s))

    def _mark_model_warm(self, model: object) -> None:
        if not isinstance(model, str) or not model.strip():
            return
        name = model.strip()
        self._model_warm_until[name] = time.monotonic() + MODEL_RESIDENT_HINT_TTL_S
        self._model_cold_until.pop(name, None)

    def _warm_hint_hit(self, name: str) -> bool:
        now = time.monotonic()
        for cached, until in list(self._model_warm_until.items()):
            if until <= now:
                self._model_warm_until.pop(cached, None)
                continue
            if _entry_matches_model({"name": cached}, name):
                return True
        return False

    def _cold_hint_hit(self, name: str) -> bool:
        now = time.monotonic()
        for cached, until in list(self._model_cold_until.items()):
            if until <= now:
                self._model_cold_until.pop(cached, None)
                continue
            if _entry_matches_model({"name": cached}, name):
                return True
        return False

    # ── health / discovery -----------------------------------------------

    async def health_check(self) -> bool:
        """Return True if Ollama is reachable and responding."""
        try:
            resp = await self._client.get("/api/tags", timeout=self._timeout(5.0))
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return False
        except httpx.RequestError:
            return False
        else:
            return resp.status_code == HTTP_OK

    async def list_models(self) -> list[str]:
        """List installed model names."""
        resp = await self._client.get("/api/tags", timeout=self._timeout(DISCOVERY_TIMEOUT_S))
        if resp.status_code != HTTP_OK:
            msg = f"list_models failed: HTTP {resp.status_code}"
            raise OllamaError(msg)
        data: dict[str, object] = resp.json()
        models = data.get("models", [])
        if not isinstance(models, list):
            return []
        return [str(m.get("name", "")) for m in models if isinstance(m, dict)]

    async def show_model(self, model: str) -> dict[str, object]:
        """Return metadata for an installed model (modelfile, parameters, etc.)."""
        resp = await self._client.post(
            "/api/show", json={"name": model}, timeout=self._timeout(DISCOVERY_TIMEOUT_S)
        )
        if resp.status_code == HTTP_NOT_FOUND:
            raise OllamaModelNotInstalledError(model)
        if resp.status_code != HTTP_OK:
            _show_error = f"show_model failed: HTTP {resp.status_code}"
            raise OllamaError(_show_error)
        data: dict[str, object] = resp.json()
        if not isinstance(data, dict):
            _non_object = "show_model returned non-object body"
            raise OllamaMalformedOutputError(_non_object)
        return data

    async def _query_model_loaded(self, name: str) -> bool | None:
        """Ask ``/api/ps`` once; return None when the hint is unavailable."""
        try:
            resp = await self._client.get("/api/ps", timeout=self._timeout(2.0))
        except httpx.HTTPError:
            return None
        if resp.status_code != HTTP_OK:
            return None
        try:
            data: dict[str, object] = resp.json()
        except ValueError:
            return None
        models = data.get("models", [])
        if not isinstance(models, list):
            return False
        return any(_entry_matches_model(entry, name) for entry in models)

    async def is_model_loaded(self, model: str | None = None) -> bool:
        """True when Ollama reports the model already resident (``/api/ps``).

        Used only as a cheap metric hint (cold vs. warm first token); any
        failure is reported as not-loaded instead of raising. Recent warm/cold
        observations are cached briefly so the metric does not add an extra
        HTTP round-trip before every streamed turn.
        """
        name = model or settings.ollama_chat_model
        if not name:
            return False
        if self._warm_hint_hit(name):
            return True
        if self._cold_hint_hit(name):
            return False
        loaded = await self._query_model_loaded(name)
        if loaded is None:
            return False
        if loaded:
            self._mark_model_warm(name)
        else:
            self._model_cold_until[name] = time.monotonic() + MODEL_COLD_HINT_TTL_S
        return loaded

    async def warm_up(
        self,
        model: str | None = None,
        keep_alive: str = DEFAULT_KEEP_ALIVE,
    ) -> bool:
        """Load a model into memory now so the first turn is not cold.

        Sends a one-token chat request with ``keep_alive``. Best-effort:
        returns False instead of raising when Ollama is down or rejects it.
        """
        name = model or settings.ollama_chat_model
        if not name:
            return False
        payload: dict[str, object] = {
            "model": name,
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
            "think": False,
            "keep_alive": keep_alive,
            "options": {"temperature": 0.0, "num_predict": 1, "think": False},
        }
        started = time.monotonic()
        ok = False
        try:
            resp = await self._client.post(
                "/api/chat",
                json=payload,
                timeout=self._timeout(WARM_UP_TIMEOUT_S),
            )
            ok = resp.status_code == HTTP_OK
        except httpx.HTTPError:
            ok = False
        if ok:
            self._mark_model_warm(name)
        log_event(
            "jarvis.api.ollama",
            "warm_up_complete" if ok else "warm_up_failed",
            level="info" if ok else "warning",
            duration_ms=round((time.monotonic() - started) * 1000.0, 1),
            details={"model": name, "ok": ok, "keep_alive": keep_alive},
        )
        return ok

    # ── chat -------------------------------------------------------------

    async def chat_stream(  # noqa: PLR0915
        self,
        messages: list[dict[str, object]],
        model: str | None = None,
        temperature: float = 0.3,
    ) -> AsyncIterator[str]:  # noqa: PLR0912, PLR0915
        """Stream chat tokens from Ollama. Raises OllamaError subclasses on failure.

        Disables Qwen3-style <think> reasoning blocks (``think: false``) and
        caps ``num_predict`` so replies stay short and fast. Any <think> blocks
        that still arrive are stripped before yielding.
        """

        async def _stream() -> AsyncIterator[str]:  # noqa: PLR0912, PLR0915
            resolved_model = model or settings.ollama_chat_model
            payload: dict[str, object] = {
                "model": resolved_model,
                "messages": messages,
                "stream": True,
                "think": False,
                # Keep the model resident between voice turns; a cold reload
                # stalls first token for tens of seconds.
                "keep_alive": DEFAULT_KEEP_ALIVE,
                "options": {
                    "temperature": temperature,
                    "num_predict": CHAT_NUM_PREDICT,
                    "think": False,
                },
            }
            task = asyncio.current_task()
            self._active_stream_task = task
            started = time.monotonic()
            first_content_ms: float | None = None
            try:
                async with self._client.stream(
                    "POST",
                    "/api/chat",
                    json=payload,
                    timeout=self._timeout(self.timeout_s),
                ) as resp:
                    if resp.status_code == HTTP_NOT_FOUND:
                        raise OllamaModelNotInstalledError(resolved_model)
                    if resp.status_code == HTTP_BAD_REQUEST:
                        body = await resp.aread()
                        text = body.decode("utf-8", errors="replace")
                        if "context length" in text.lower() or "context" in text.lower():
                            raise OllamaContextLengthError(text)
                        raise OllamaMalformedOutputError(text)
                    resp.raise_for_status()
                    self._mark_model_warm(resolved_model)
                    buffer = ""
                    in_think = False
                    async for line in resp.aiter_lines():
                        if not line.strip():
                            continue
                        obj: dict[str, object] = json.loads(line)
                        message = obj.get("message", {})
                        content = ""
                        if isinstance(message, dict):
                            content_val = message.get("content", "")
                            if isinstance(content_val, str):
                                content = content_val
                        if content:
                            if first_content_ms is None:
                                first_content_ms = round((time.monotonic() - started) * 1000.0, 1)
                            buffer += content
                            while True:
                                if in_think:
                                    close_idx = buffer.find("</think>")
                                    if close_idx == -1:
                                        hold = _partial_tag_suffix(buffer, "</think>")
                                        if hold:
                                            buffer = buffer[-hold:]
                                        else:
                                            buffer = ""
                                        break
                                    buffer = buffer[close_idx + len("</think>") :]
                                    in_think = False
                                else:
                                    open_idx = buffer.find("<think>")
                                    if open_idx == -1:
                                        hold = _partial_tag_suffix(buffer, "<think>")
                                        if hold:
                                            safe = buffer[:-hold]
                                            if safe:
                                                yield safe
                                            buffer = buffer[-hold:]
                                        else:
                                            if buffer:
                                                yield buffer
                                            buffer = ""
                                        break
                                    if open_idx > 0:
                                        yield buffer[:open_idx]
                                    buffer = buffer[open_idx + len("<think>") :]
                                    in_think = True
                        if obj.get("done"):
                            if not in_think and buffer:
                                hold = _partial_tag_suffix(buffer, "<think>")
                                if hold:
                                    safe = buffer[:-hold]
                                    if safe:
                                        yield safe
                                else:
                                    yield buffer
                                buffer = ""
                            return
            finally:
                if self._active_stream_task is task:
                    self._active_stream_task = None
                log_event(
                    "jarvis.api.ollama",
                    "chat_stream_complete",
                    duration_ms=round((time.monotonic() - started) * 1000.0, 1),
                    details={
                        "model": resolved_model,
                        "first_token_ms": first_content_ms,
                    },
                )

        async for chunk in _stream():
            if chunk:
                yield chunk

    async def chat_structured(
        self,
        messages: list[dict[str, object]],
        schema: dict[str, object],
        model: str | None = None,
        temperature: float = 0.1,
    ) -> dict[str, object]:
        """Request a structured (JSON-schema-constrained) response.

        Validates the parsed JSON against `schema`. Raises
        OllamaMalformedOutputError if the model's output does not conform.
        Temperature defaults low (0.1) for deterministic action planning.
        """

        resolved_model = model or settings.ollama_chat_model

        async def _structured() -> dict[str, object]:
            payload: dict[str, object] = {
                "model": resolved_model,
                "messages": messages,
                "stream": False,
                "format": schema,
                "think": False,
                # Same warm-model guarantee for tool-proposal generations.
                "keep_alive": DEFAULT_KEEP_ALIVE,
                "options": {
                    "temperature": temperature,
                    "num_predict": CHAT_NUM_PREDICT,
                    "think": False,
                },
            }
            resp = await self._client.post(
                "/api/chat",
                json=payload,
                timeout=self._timeout(self.timeout_s),
            )
            if resp.status_code == HTTP_NOT_FOUND:
                raise OllamaModelNotInstalledError(resolved_model)
            if resp.status_code == HTTP_BAD_REQUEST:
                body = await resp.aread()
                text = body.decode("utf-8", errors="replace")
                if "context length" in text.lower() or "context" in text.lower():
                    raise OllamaContextLengthError(text)
                raise OllamaMalformedOutputError(text)
            resp.raise_for_status()
            self._mark_model_warm(resolved_model)
            data: dict[str, object] = resp.json()
            message = data.get("message", {})
            if not isinstance(message, dict):
                _msg = "chat response missing message object"
                raise OllamaMalformedOutputError(_msg)
            content = message.get("content", "")
            if isinstance(content, str):
                content = re.sub(
                    r"<think>.*?</think>", "", content, flags=re.DOTALL | re.IGNORECASE
                ).strip()
            if not isinstance(content, str) or not content.strip():
                _msg = "chat response missing text content"
                raise OllamaMalformedOutputError(_msg)
            parsed: dict[str, object] | None = extract_json_object(content)
            if parsed is None:
                # Preserve strict failure semantics for truly non-JSON output
                # and for valid JSON that is not an object.
                try:
                    raw: object = json.loads(content)
                except json.JSONDecodeError as exc:
                    _msg = f"model output is not valid JSON: {exc}"
                    raise OllamaMalformedOutputError(_msg) from exc
                if not isinstance(raw, dict):
                    _msg = "model output JSON is not an object"
                    raise OllamaMalformedOutputError(_msg)
                parsed = cast(dict[str, object], raw)
            _validate_against_schema(parsed, schema)
            return parsed

        started = time.monotonic()
        try:
            result = cast(dict[str, object], await _retry(_structured))
        except Exception as exc:  # noqa: BLE001 — re-raised after timing log
            log_event(
                "jarvis.api.ollama",
                "chat_structured_failed",
                level="warning",
                duration_ms=round((time.monotonic() - started) * 1000.0, 1),
                details={"model": resolved_model, "error": type(exc).__name__},
            )
            raise
        log_event(
            "jarvis.api.ollama",
            "chat_structured_complete",
            duration_ms=round((time.monotonic() - started) * 1000.0, 1),
            details={"model": resolved_model},
        )
        return result

    # ── embeddings -------------------------------------------------------

    async def embed(self, text: str, model: str | None = None) -> list[float]:
        """Get embeddings for text via Ollama."""
        payload: dict[str, object] = {
            "model": model or settings.ollama_embedding_model,
            "prompt": text,
        }
        resp = await self._client.post(
            "/api/embeddings", json=payload, timeout=self._timeout(EMBED_TIMEOUT_S)
        )
        if resp.status_code == HTTP_NOT_FOUND:
            raise OllamaModelNotInstalledError(str(payload["model"]))
        if resp.status_code != HTTP_OK:
            _msg = f"embed failed: HTTP {resp.status_code}"
            raise OllamaError(_msg)
        data: dict[str, object] = resp.json()
        embedding = data.get("embedding", [])
        return [float(x) for x in embedding] if isinstance(embedding, list) else []

    # ── control / metrics ------------------------------------------------

    async def cancel_generation(self) -> None:
        """Cancel the current Ollama generation (best-effort)."""
        task = self._active_stream_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        try:
            await self._client.post("/api/generate/cancel", timeout=self._timeout(CANCEL_TIMEOUT_S))
        except httpx.RequestError:
            pass  # cancel is best-effort

    async def get_runtime_metrics(self) -> dict[str, object]:
        """Return Ollama runtime metrics if available."""
        try:
            resp = await self._client.get("/api/version", timeout=self._timeout(2.0))
            if resp.status_code == HTTP_OK:
                data: dict[str, object] = resp.json()
                return data
        except httpx.RequestError:
            pass
        return {}

    async def close(self) -> None:
        task = self._active_stream_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        self._active_stream_task = None
        self._model_warm_until.clear()
        self._model_cold_until.clear()
        await self._client.aclose()


# ── JSON schema validation ------------------------------------------------


def _validate_against_schema(instance: dict[str, object], schema: dict[str, object]) -> None:
    """Lightweight structural validation of `instance` against `schema`.

    Supports: type (object/string/number/integer/boolean/array), required,
    properties, additionalProperties:false, enum, minLength/maxLength,
    minimum/maximum, items. Raises OllamaMalformedOutputError on violation.
    This is intentionally small and dependency-free; do not expand without
    an explicit need — the schema contracts are simple.
    """
    SchemaValidator(instance, schema).validate()


class SchemaValidator:
    """Structural validator for JSON-schema-like constraints.

    Each `_check_*` method is small to avoid PLR0915 (too-many-statements).
    """

    def __init__(self, instance: dict[str, object], schema: dict[str, object]) -> None:
        self.instance = instance
        self.schema = schema

    def validate(self) -> None:
        self._check(self.instance, self.schema, "")

    # -- dispatch -----------------------------------------------------------

    def _check(self, node: Any, subschema: dict[str, object], path: str) -> None:
        expected_type = subschema.get("type")
        if isinstance(expected_type, str):
            self._check_type(node, expected_type, path, subschema)
        if isinstance(node, dict) and expected_type == "object":
            self._check_object(node, subschema, path)
        elif isinstance(node, list) and expected_type == "array":
            self._check_array(node, subschema, path)
        elif isinstance(node, str) and expected_type == "string":
            self._check_string(node, subschema, path)
        elif isinstance(node, bool) and expected_type == "boolean":
            self._check_boolean(node, subschema, path)
        elif (
            isinstance(node, (int, float))
            and not isinstance(node, bool)
            and expected_type in ("number", "integer")
        ):
            self._check_number(node, subschema, path)

    # -- type ---------------------------------------------------------------

    def _check_type(
        self, node: Any, expected_type: str, path: str, subschema: dict[str, object]
    ) -> None:
        ok = False
        if expected_type == "object":
            ok = isinstance(node, dict)
        elif expected_type == "array":
            ok = isinstance(node, list)
        elif expected_type == "string":
            ok = isinstance(node, str)
        elif expected_type == "boolean":
            ok = isinstance(node, bool)
        elif expected_type in ("number", "integer"):
            ok = isinstance(node, (int, float)) and not isinstance(node, bool)
            if expected_type == "integer" and ok and isinstance(node, float):
                ok = node.is_integer()
        if not ok:
            _msg = f"at {path or 'root'}: expected type {expected_type}, got {type(node).__name__}"
            raise OllamaMalformedOutputError(_msg)

    # -- object -------------------------------------------------------------

    def _check_object(
        self, node: dict[str, object], subschema: dict[str, object], path: str
    ) -> None:
        required = subschema.get("required", [])
        if isinstance(required, list):
            for key in required:
                if key not in node:
                    _msg = f"at {path or 'root'}: missing required property '{key}'"
                    raise OllamaMalformedOutputError(_msg)
        properties = subschema.get("properties", {})
        if isinstance(properties, dict):
            for key, value in node.items():
                if key in properties:
                    self._check(
                        value,
                        properties[key] if isinstance(properties[key], dict) else {},
                        f"{path}.{key}",
                    )
                else:
                    additional = subschema.get("additionalProperties", True)
                    if additional is False:
                        _msg = (
                            f"at {path}.{key}: additional property not allowed "
                            "(additionalProperties:false)"
                        )
                        raise OllamaMalformedOutputError(_msg)

    # -- array --------------------------------------------------------------

    def _check_array(self, node: list[object], subschema: dict[str, object], path: str) -> None:
        items = subschema.get("items")
        if isinstance(items, dict):
            for idx, item in enumerate(node):
                self._check(item, items, f"{path}[{idx}]")

    # -- string -------------------------------------------------------------

    def _check_string(self, node: str, subschema: dict[str, object], path: str) -> None:
        enum = subschema.get("enum")
        if isinstance(enum, list) and node not in enum:
            _msg = f"at {path}: value '{node}' not in enum {enum}"
            raise OllamaMalformedOutputError(_msg)
        min_len = subschema.get("minLength")
        if isinstance(min_len, int) and len(node) < min_len:
            _msg = f"at {path}: string shorter than minLength {min_len}"
            raise OllamaMalformedOutputError(_msg)
        max_len = subschema.get("maxLength")
        if isinstance(max_len, int) and len(node) > max_len:
            _msg = f"at {path}: string longer than maxLength {max_len}"
            raise OllamaMalformedOutputError(_msg)

    # -- boolean ------------------------------------------------------------

    def _check_boolean(self, node: bool, subschema: dict[str, object], path: str) -> None:
        # boolean has no facets beyond type.
        _ = node, subschema, path

    # -- number -------------------------------------------------------------

    def _check_number(self, node: float, subschema: dict[str, object], path: str) -> None:
        minimum = subschema.get("minimum")
        if isinstance(minimum, (int, float)) and node < minimum:
            _msg = f"at {path}: value {node} below minimum {minimum}"
            raise OllamaMalformedOutputError(_msg)
        maximum = subschema.get("maximum")
        if isinstance(maximum, (int, float)) and node > maximum:
            _msg = f"at {path}: value {node} above maximum {maximum}"
            raise OllamaMalformedOutputError(_msg)
